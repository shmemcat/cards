from datetime import timedelta
import io
import json

from argon2.exceptions import VerificationError
import jwt
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError

from cards_accounts.account_sessions import AccountSession
from cards_accounts.auth_utils import hash_password, verify_password
from cards_accounts.deletions import DeletionRequest
from cards_accounts.email_utils import hash_token
from cards_accounts.extensions import db
from cards_accounts.models import User
from cards_accounts.time_utils import utcnow
from tests.conftest import ORIGIN, PASSWORD, SECRET, post, private_headers, sign_in


def _jwt_headers(user_id=42, auth_version=0):
    token = jwt.encode(
        {"sub": str(user_id), "av": auth_version}, SECRET, algorithm="HS256"
    )
    return {"Authorization": f"Bearer {token}"}


def test_concurrent_session_revocation_during_last_seen_update_returns_unauthenticated(
    client, app, user, monkeypatch
):
    sign_in(client)
    with app.app_context():
        row = AccountSession.query.filter_by(user_id=user).one()
        row.last_seen_at = utcnow() - timedelta(minutes=5)
        token_hash = row.token_hash
        db.session.commit()

    real_get = db.session.get
    deleted_once = False

    def racing_get(model, ident, *args, **kwargs):
        nonlocal deleted_once
        result = real_get(model, ident, *args, **kwargs)
        if model is AccountSession and result is not None and not deleted_once:
            deleted_once = True
            # Simulate another worker revoking the session after we loaded it.
            db.session.execute(
                text("DELETE FROM account_sessions WHERE token_hash = :h"),
                {"h": token_hash},
            )
        return result

    monkeypatch.setattr(db.session, "get", racing_get)
    res = client.post("/_internal/accounts/v1/session", headers=private_headers())
    assert res.status_code == 200
    assert res.json["user"] is None
    assert res.json["session"] is None


def test_concurrent_session_revocation_during_expiry_slide_returns_anonymous_session(
    client, app, user, monkeypatch
):
    sign_in(client)
    with app.app_context():
        row = AccountSession.query.filter_by(user_id=user).one()
        # Fresh last_seen_at skips current_session()'s commit, while expires_at
        # triggers session_response()'s sliding-window update.
        row.last_seen_at = utcnow()
        row.expires_at = utcnow() + timedelta(days=370)
        token_hash = row.token_hash
        db.session.commit()

    real_commit = db.session.commit
    triggered = False

    def racing_commit():
        nonlocal triggered
        if not triggered:
            triggered = True
            db.session.execute(
                text("DELETE FROM account_sessions WHERE token_hash = :h"),
                {"h": token_hash},
            )
        return real_commit()

    monkeypatch.setattr(db.session, "commit", racing_commit)
    res = client.get("/account/session")
    assert res.status_code == 200
    assert res.json["user"] is None
    assert res.json["csrf_token"]
    assert "Set-Cookie" in res.headers


def test_concurrent_session_delete_of_expired_session_handles_stale_data(
    client, app, user, monkeypatch
):
    sign_in(client)
    with app.app_context():
        row = AccountSession.query.filter_by(user_id=user).one()
        row.expires_at = utcnow() - timedelta(seconds=5)
        db.session.commit()

    real_commit = db.session.commit
    failed_once = False

    def stale_commit():
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise StaleDataError("concurrently deleted")
        return real_commit()

    monkeypatch.setattr(db.session, "commit", stale_commit)
    res = client.get("/account/session")
    assert res.status_code == 200
    assert res.json["user"] is None
    assert res.json["csrf_token"]


def test_logout_handles_concurrently_deleted_session_without_500(
    client, app, user, monkeypatch
):
    signed = sign_in(client)
    csrf = signed.json["csrf_token"]
    with app.app_context():
        token_hash = AccountSession.query.filter_by(user_id=user).one().token_hash

    from cards_accounts import account_sessions

    real_new_session = account_sessions.new_session

    def racing_new_session(u=None):
        # Row was already loaded by protect_account(); delete it before rotation.
        db.session.execute(
            text("DELETE FROM account_sessions WHERE token_hash = :h"),
            {"h": token_hash},
        )
        return real_new_session(u)

    monkeypatch.setattr(account_sessions, "new_session", racing_new_session)
    res = client.post(
        "/account/logout",
        json={},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )
    assert res.status_code == 200
    assert res.json["user"] is None
    assert res.json["csrf_token"]


def test_verify_password_handles_invalid_hash_verification_error_and_bad_types(
    monkeypatch,
):
    valid_hash = hash_password(PASSWORD)
    assert verify_password(PASSWORD, valid_hash) is True
    assert verify_password("wrong", valid_hash) is False
    assert verify_password(PASSWORD, "not-an-argon2-hash") is False
    assert verify_password(PASSWORD, "") is False
    assert verify_password(PASSWORD, None) is False
    assert verify_password(None, valid_hash) is False

    from cards_accounts import auth_utils

    class FailingHasher:
        def verify(self, *args, **kwargs):
            raise VerificationError("corrupt")

    monkeypatch.setattr(auth_utils, "_hasher", FailingHasher())
    assert verify_password(PASSWORD, valid_hash) is False


def test_corrupted_password_hash_returns_401_on_login_and_delete(client, app, user):
    with app.app_context():
        u = db.session.get(User, user)
        u.password_hash = "corrupted-non-argon2-hash"
        db.session.commit()

    assert (
        client.post(
            "/login", json={"username": "existing_player", "password": PASSWORD}
        ).status_code
        == 401
    )
    assert (
        post(
            client, "login", {"username": "existing_player", "password": PASSWORD}
        ).status_code
        == 401
    )
    assert (
        client.delete(
            "/account",
            json={"password": PASSWORD},
            headers=_jwt_headers(user),
        ).status_code
        == 401
    )


def test_app_enforces_max_content_length_and_account_delete_chunked_cap(
    client, app, user
):
    assert app.config["MAX_CONTENT_LENGTH"] == 64 * 1024
    oversized = '{"username":"' + ("a" * 66000) + '"}'
    assert (
        client.post(
            "/login", data=oversized, content_type="application/json"
        ).status_code
        == 413
    )

    signed = sign_in(client)
    csrf = signed.json["csrf_token"]
    chunked_payload = (
        '{"password":"' + ("x" * 17000) + '"}'
    ).encode("utf-8")
    res = client.post(
        "/account/delete",
        headers={
            "Origin": ORIGIN,
            "X-CSRF-Token": csrf,
            "Transfer-Encoding": "chunked",
        },
        environ_overrides={
            "CONTENT_LENGTH": "",
            "CONTENT_TYPE": "application/json",
            "wsgi.input_terminated": True,
            "wsgi.input": io.BytesIO(chunked_payload),
        },
    )
    assert res.status_code == 413


def test_account_delete_does_not_deref_none_on_second_session_user_call(
    client, app, user, monkeypatch
):
    sign_in(client)
    from cards_accounts import account_routes

    real_session_user = account_routes.session_user
    calls = 0

    def flapping_session_user():
        nonlocal calls
        calls += 1
        if calls == 1:
            return real_session_user()
        return None

    monkeypatch.setattr(account_routes, "session_user", flapping_session_user)
    res = post(client, "delete", {"password": PASSWORD})
    assert res.status_code == 200
    assert calls == 1


@pytest.mark.parametrize("payload", [[1, 2], "text", 123, True, None])
def test_legacy_auth_endpoints_reject_non_dict_json_with_400(client, user, payload):
    headers = _jwt_headers(user)
    raw = json.dumps(payload)
    endpoints = [
        ("POST", "/register", {}),
        ("POST", "/login", {}),
        ("POST", "/verify-email", {}),
        ("POST", "/forgot-password", {}),
        ("POST", "/reset-password", {}),
        ("POST", "/resend-verification", {}),
        ("PATCH", "/profile", headers),
        ("DELETE", "/account", headers),
    ]
    for method, path, hdrs in endpoints:
        res = client.open(
            path,
            method=method,
            data=raw,
            content_type="application/json",
            headers=hdrs,
        )
        assert res.status_code == 400, f"{method} {path} returned {res.status_code}"


def test_legacy_auth_endpoints_reject_malformed_json_and_non_string_fields(
    client, user
):
    headers = _jwt_headers(user)
    assert (
        client.post(
            "/login", data="{not-json", content_type="application/json"
        ).status_code
        == 400
    )
    cases = [
        ("POST", "/register", {"username": 123, "email": "a@b.test", "password": PASSWORD}, {}),
        ("POST", "/register", {"username": "valid_u", "email": ["a@b.test"], "password": PASSWORD}, {}),
        ("POST", "/register", {"username": "valid_u", "email": "a@b.test", "password": 12345678}, {}),
        ("POST", "/login", {"username": 123, "password": PASSWORD}, {}),
        ("POST", "/login", {"username": "existing_player", "password": ["pw"]}, {}),
        ("POST", "/verify-email", {"token": 12345}, {}),
        ("POST", "/forgot-password", {"email": {"addr": "a@b.test"}}, {}),
        ("POST", "/reset-password", {"token": 123, "password": PASSWORD}, {}),
        ("POST", "/reset-password", {"token": "tok", "password": 12345678}, {}),
        ("POST", "/resend-verification", {"email": 999}, {}),
        ("PATCH", "/profile", {"profile_icon": 123}, headers),
        ("PATCH", "/profile", {"email": ["new@example.test"]}, headers),
        ("DELETE", "/account", {"password": 12345678}, headers),
    ]
    for method, path, body_data, hdrs in cases:
        res = client.open(path, method=method, json=body_data, headers=hdrs)
        assert res.status_code == 400, f"{method} {path} {body_data} -> {res.status_code}"


def test_legacy_login_performs_dummy_password_verify_for_unknown_user(
    client, monkeypatch
):
    from cards_accounts import auth_routes

    calls = []
    real_verify = auth_routes.verify_password

    def spy_verify(plain, hashed):
        calls.append((plain, hashed))
        return real_verify(plain, hashed)

    monkeypatch.setattr(auth_routes, "verify_password", spy_verify)
    res = client.post(
        "/login", json={"username": "no_such_user", "password": PASSWORD}
    )
    assert res.status_code == 401
    assert len(calls) == 1
    assert calls[0][0] == PASSWORD
    assert calls[0][1].startswith("$argon2")


def test_legacy_register_and_email_change_enforce_email_length_and_integrity_error(
    client, app, user, monkeypatch
):
    long_email = ("a" * 245) + "@example.test"
    assert len(long_email) > 255
    assert (
        client.post(
            "/register",
            json={"username": "long_email_user", "email": long_email, "password": PASSWORD},
        ).status_code
        == 400
    )
    assert (
        client.patch(
            "/profile",
            json={"email": long_email},
            headers=_jwt_headers(user),
        ).status_code
        == 400
    )

    real_commit = db.session.commit
    fail_next = True

    def conflicting_commit():
        nonlocal fail_next
        if fail_next:
            fail_next = False
            raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
        return real_commit()

    monkeypatch.setattr(db.session, "commit", conflicting_commit)
    reg = client.post(
        "/register",
        json={"username": "race_user", "email": "race@example.test", "password": PASSWORD},
    )
    assert reg.status_code == 409

    fail_next = True
    emails_sent = []
    monkeypatch.setattr(
        "cards_accounts.auth_routes.send_verification_email",
        lambda *args: emails_sent.append(args),
    )
    patch = client.patch(
        "/profile",
        json={"email": "race2@example.test"},
        headers=_jwt_headers(user),
    )
    assert patch.status_code == 409
    assert emails_sent == []


def test_legacy_verify_email_rejects_null_expiry_and_pending_deletion(client, app):
    with app.app_context():
        u1 = User(
            username="null_exp_user",
            email="nullexp@example.test",
            password_hash=hash_password(PASSWORD),
            email_verified=False,
            verification_token=hash_token("tok-null-exp"),
            verification_expires=None,
        )
        u2 = User(
            username="deleting_user",
            email="deleting@example.test",
            password_hash=hash_password(PASSWORD),
            email_verified=False,
            verification_token=hash_token("tok-deleting"),
            verification_expires=utcnow() + timedelta(hours=1),
        )
        db.session.add_all([u1, u2])
        db.session.commit()
        u1_id, u2_id = u1.id, u2.id
        db.session.add(DeletionRequest(user_id=u2_id))
        db.session.commit()

    assert client.post("/verify-email", json={"token": "tok-null-exp"}).status_code == 400
    assert client.post("/verify-email", json={"token": "tok-deleting"}).status_code == 400
    with app.app_context():
        assert db.session.get(User, u1_id).email_verified is False
        assert db.session.get(User, u2_id).email_verified is False


def test_legacy_me_and_profile_guard_concurrent_user_deletion(
    client, app, user, monkeypatch
):
    from cards_accounts.account_contracts import AccountIdentity

    ghost = AccountIdentity(user, "existing_player", "cat", True, "argyle", "single-leaves")
    monkeypatch.setattr(
        "cards_accounts.jwt_utils.get_current_user",
        lambda: _set_current_user(ghost),
    )
    with app.app_context():
        db.session.delete(db.session.get(User, user))
        db.session.commit()

    assert client.get("/me").status_code == 401
    assert client.patch("/profile", json={"profile_icon": "dog"}).status_code == 401


def _set_current_user(identity):
    from flask import g

    g.current_user = identity
    return identity


def test_username_validation_error_uses_utf8_en_dash(client):
    expected = "3\u201364"
    legacy = client.post(
        "/register",
        json={"username": "a", "email": "short@example.test", "password": PASSWORD},
    )
    assert legacy.status_code == 400
    assert expected in legacy.json["error"]
    assert "â€“" not in legacy.json["error"]

    shared = post(
        client,
        "register",
        {"username": "a", "email": "short@example.test", "password": PASSWORD},
    )
    assert shared.status_code == 400
    assert expected in shared.json["error"]
    assert "â€“" not in shared.json["error"]


def test_profile_icons_deduplicated_and_match_frontend():
    import ast
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    auth_src = (repo_root / "api" / "cards_accounts" / "auth_routes.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(auth_src)
    raw_icons = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "VALID_PROFILE_ICONS"
            for t in node.targets
        ):
            raw_icons = [elt.value for elt in node.value.elts]
            break

    assert raw_icons, "VALID_PROFILE_ICONS not found"
    assert len(raw_icons) == len(set(raw_icons)), "Duplicate icons in VALID_PROFILE_ICONS"

    js_src = (repo_root / "public" / "profile-icons.js").read_text(encoding="utf-8")
    js_icons = json.loads(
        js_src.split("export const PROFILE_ICONS = ", 1)[1].strip().rstrip(";")
    )
    js_keys = [entry["key"] for entry in js_icons]
    assert len(js_keys) == len(set(js_keys)), "Duplicate keys in public/profile-icons.js"
    assert set(js_keys) == set(raw_icons)
    assert {"seal", "unicorn"} <= set(js_keys)


def test_public_profiles_batches_deletion_check_without_n_plus_1(client, app):
    from sqlalchemy import event

    with app.app_context():
        users = [
            User(
                username=f"batch_user_{i}",
                email=f"batch_{i}@example.test",
                password_hash="not-checked",
                email_verified=True,
                profile_icon="cat",
            )
            for i in range(10)
        ]
        db.session.add_all(users)
        db.session.commit()
        ids = [u.id for u in users]
        db.session.add_all(
            [DeletionRequest(user_id=ids[0]), DeletionRequest(user_id=ids[5])]
        )
        db.session.commit()

    # Warm optional-table schema cache once before counting steady-state SQL.
    client.post(
        "/_internal/accounts/v1/profiles",
        json={"user_ids": [ids[1]]},
        headers=private_headers(),
    )

    statements = []
    with app.app_context():
        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record)
        try:
            res = client.post(
                "/_internal/accounts/v1/profiles",
                json={"user_ids": ids},
                headers=private_headers(),
            )
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

    assert res.status_code == 200
    returned_ids = {p["id"] for p in res.json["profiles"]}
    assert returned_ids == set(ids) - {ids[0], ids[5]}
    deletion_queries = [s for s in statements if "account_deletion_requests" in s]
    assert len(deletion_queries) == 1
    assert not any("sqlite_master" in s or "PRAGMA" in s for s in statements)


def test_internal_session_avoids_duplicate_deletion_query(client, app, user):
    from sqlalchemy import event

    sign_in(client)
    # Warm schema cache once.
    client.post("/_internal/accounts/v1/session", headers=private_headers())

    statements = []
    with app.app_context():
        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record)
        try:
            res = client.post(
                "/_internal/accounts/v1/session", headers=private_headers()
            )
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

    assert res.status_code == 200
    assert res.json["user"]["id"] == user
    deletion_queries = [s for s in statements if "account_deletion_requests" in s]
    assert len(deletion_queries) == 1
    assert not any("sqlite_master" in s or "PRAGMA" in s for s in statements)


def test_schema_cache_eliminates_steady_state_reflection_and_invalidates_on_ddl(
    client, app, user
):
    from sqlalchemy import event
    from cards_accounts.schema import table_columns

    sign_in(client)
    assert client.get("/account/session").status_code == 200

    statements = []
    with app.app_context():
        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record)
        try:
            assert client.get("/account/session").status_code == 200
            assert (
                post(
                    client,
                    "profile",
                    {
                        "card_back": {"game": "golf", "design": "ginkgo"},
                        "turn_sound": {"game": "golf", "enabled": True},
                    },
                ).status_code
                == 200
            )
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

        assert not any(
            "sqlite_master" in s or "PRAGMA table" in s for s in statements
        )

        with db.engine.begin() as conn:
            conn.execute(text("DROP TABLE account_card_backs"))
        assert table_columns("account_card_backs") is None


def test_new_session_throttles_expired_session_sweep(app):
    from sqlalchemy import event

    c1 = app.test_client()
    c2 = app.test_client()
    assert c1.get("/account/session").status_code == 200

    statements = []
    with app.app_context():
        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record)
        try:
            assert c2.get("/account/session").status_code == 200
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

    assert not any(
        "DELETE FROM account_sessions WHERE account_sessions.expires_at" in s
        for s in statements
    )


def test_utcnow_emits_no_deprecation_warnings():
    import warnings
    from datetime import datetime

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        now = utcnow()
    assert isinstance(now, datetime)
    assert now.tzinfo is None
    assert caught == []


@pytest.mark.parametrize(
    "payload",
    [
        {"card_back": {"game": "golf", "design": "ginkgo"}},
        {"turn_sound": {"game": "golf", "enabled": True}},
        {"profile_icon": "dog"},
        {"email": "newaddr@example.test"},
    ],
)
def test_account_profile_concurrent_user_deletion_returns_401(
    client, app, user, monkeypatch, payload
):
    from cards_accounts import account_routes

    sign_in(client)
    real_session_user = account_routes.session_user
    sent_emails = []
    monkeypatch.setattr(
        account_routes,
        "send_account_email",
        lambda *args, **kwargs: sent_emails.append(args),
    )

    def racing_session_user():
        loaded = real_session_user()
        assert loaded is not None
        # Simulate another worker completing user deletion after session_user().
        db.session.execute(
            text("DELETE FROM users WHERE id = :uid"), {"uid": loaded.id}
        )
        return loaded

    monkeypatch.setattr(account_routes, "session_user", racing_session_user)
    res = post(client, "profile", payload)
    assert res.status_code == 401
    assert sent_emails == []


def test_account_profile_concurrent_pending_deletion_blocks_writes_and_email(
    client, app, user, monkeypatch
):
    from cards_accounts import account_routes
    from cards_accounts.models import CardBackOption, TurnSoundOption

    sign_in(client)
    real_session_user = account_routes.session_user
    sent_emails = []
    monkeypatch.setattr(
        account_routes,
        "send_account_email",
        lambda *args, **kwargs: sent_emails.append(args),
    )

    def racing_session_user():
        loaded = real_session_user()
        assert loaded is not None
        # Simulate concurrent account deletion inserting a DeletionRequest.
        db.session.add(DeletionRequest(user_id=loaded.id))
        db.session.flush()
        return loaded

    monkeypatch.setattr(account_routes, "session_user", racing_session_user)
    res = post(
        client,
        "profile",
        {
            "profile_icon": "dog",
            "email": "deleting-race@example.test",
            "card_back": {"game": "golf", "design": "ginkgo"},
            "turn_sound": {"game": "golf", "enabled": True},
        },
    )
    assert res.status_code == 401
    assert sent_emails == []
    with app.app_context():
        persisted = db.session.get(User, user)
        assert persisted.profile_icon == "cat"
        assert persisted.email == "existing@example.test"
        assert CardBackOption.query.filter_by(user_id=user).all() == []
        assert TurnSoundOption.query.filter_by(user_id=user).all() == []


def test_account_profile_handles_stale_data_error_on_commit(
    client, app, user, monkeypatch
):
    from cards_accounts import account_routes

    sign_in(client)
    sent_emails = []
    monkeypatch.setattr(
        account_routes,
        "send_account_email",
        lambda *args, **kwargs: sent_emails.append(args),
    )

    real_commit = db.session.commit
    failed_once = False

    def stale_commit():
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise StaleDataError("concurrently deleted")
        return real_commit()

    monkeypatch.setattr(db.session, "commit", stale_commit)
    res = post(client, "profile", {"profile_icon": "dog", "email": "stale@example.test"})
    assert res.status_code == 401
    assert sent_emails == []


def test_login_handles_concurrent_session_revocation_after_new_session_commit(
    client, app, user, monkeypatch
):
    from cards_accounts import account_sessions

    real_new_session = account_sessions.new_session
    revoked_once = False

    def racing_new_session(u=None):
        nonlocal revoked_once
        row, raw = real_new_session(u)
        if u is not None and not revoked_once:
            revoked_once = True
            # Simulate concurrent password reset / deletion revoking the freshly
            # committed session right before session_response reads row.user_id.
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": u.id},
            )
            db.session.commit()
        return row, raw

    monkeypatch.setattr(account_sessions, "new_session", racing_new_session)
    res = post(
        client,
        "login",
        {"username": "existing_player", "password": PASSWORD},
    )
    assert revoked_once is True
    assert res.status_code == 200
    assert res.json["user"] is None
    assert res.json["csrf_token"]
    assert "Set-Cookie" in res.headers


def test_non_ascii_csrf_and_internal_bearer_tokens_return_clean_errors(
    client, app, user
):
    sign_in(client)
    res = client.post(
        "/account/profile",
        json={"profile_icon": "dog"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": "\xe9"},
    )
    assert res.status_code == 403
    assert res.json["code"] == "CSRF_INVALID"

    internal_res = client.post(
        "/_internal/accounts/v1/session",
        headers={"X-Cards-Service": "hearts", "Authorization": "Bearer \xe9"},
    )
    assert internal_res.status_code == 401
    assert internal_res.json["error"] == "Unauthorized"

    with app.app_context():
        row = AccountSession.query.filter_by(user_id=user).one()
        row.credential_hash = "non-ascii-\xe9"
        db.session.commit()
    session_res = client.get("/account/session")
    assert session_res.status_code == 200
    assert session_res.json["user"] is None


@pytest.mark.parametrize(
    "race_kind",
    [
        "password_reset",
        "logout",
        "email_unverified",
        "password_hash_changed",
        "expired_session",
    ],
)
def test_account_profile_rejects_revoked_or_unverified_session_under_lock(
    client, app, user, monkeypatch, race_kind
):
    from cards_accounts import account_routes
    from cards_accounts.account_security import reset_password_with_token
    from cards_accounts.models import PasswordResetToken

    sign_in(client)
    real_session_user = account_routes.session_user
    sent_emails = []
    monkeypatch.setattr(
        account_routes,
        "send_account_email",
        lambda *args, **kwargs: sent_emails.append(args),
    )

    def racing_session_user():
        loaded = real_session_user()
        assert loaded is not None
        if race_kind == "password_reset":
            raw_token = "reset-race-token-123"
            db.session.add(
                PasswordResetToken(
                    user_id=loaded.id,
                    token_hash=hash_token(raw_token),
                    expires_at=utcnow() + timedelta(hours=1),
                )
            )
            db.session.commit()
            assert reset_password_with_token(raw_token, "NewStrongPass!999") is True
        elif race_kind == "logout":
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": loaded.id},
            )
        elif race_kind == "email_unverified":
            db.session.execute(
                text("UPDATE users SET email_verified = 0 WHERE id = :uid"),
                {"uid": loaded.id},
            )
        elif race_kind == "password_hash_changed":
            db.session.execute(
                text("UPDATE users SET password_hash = :ph WHERE id = :uid"),
                {"ph": hash_password("AnotherStrongPass!999"), "uid": loaded.id},
            )
        elif race_kind == "expired_session":
            AccountSession.query.filter_by(user_id=loaded.id).update(
                {"expires_at": utcnow() - timedelta(seconds=10)},
                synchronize_session=False,
            )
        return loaded

    monkeypatch.setattr(account_routes, "session_user", racing_session_user)
    res = post(
        client,
        "profile",
        {"profile_icon": "dog", "email": "attacker@evil.test"},
    )
    assert res.status_code == 401
    assert sent_emails == []
    with app.app_context():
        persisted = db.session.get(User, user)
        assert persisted.email == "existing@example.test"
        assert persisted.profile_icon == "cat"


def test_account_profile_email_change_passes_captured_email_string(
    client, app, user, monkeypatch
):
    from cards_accounts import account_routes

    sign_in(client)
    captured = []
    real_send = account_routes.send_account_email

    def spy_send(recipient, token, kind):
        captured.append((recipient, kind))
        return real_send(recipient, token, kind)

    monkeypatch.setattr(account_routes, "send_account_email", spy_send)
    res = post(client, "profile", {"email": "captured@example.test"})
    assert res.status_code == 200
    assert captured == [("captured@example.test", "verify")]


@pytest.mark.parametrize(
    "race_kind",
    [
        "password_reset",
        "deletion_request",
        "user_deleted",
        "email_unverified",
        "stale_commit",
        "deleted_before_serialize",
    ],
)
def test_legacy_patch_profile_jwt_handles_concurrent_revocation_and_stale_rows(
    client, app, user, monkeypatch, race_kind
):
    from cards_accounts import jwt_utils
    from cards_accounts.account_security import reset_password_with_token
    from cards_accounts.models import PasswordResetToken

    sent_emails = []
    monkeypatch.setattr(
        "cards_accounts.auth_routes.send_verification_email",
        lambda *args: sent_emails.append(args),
    )

    real_get_current_user = jwt_utils.get_current_user

    def racing_get_current_user():
        ident = real_get_current_user()
        assert ident is not None
        if race_kind == "password_reset":
            raw_token = "legacy-reset-race-123"
            db.session.add(
                PasswordResetToken(
                    user_id=ident.id,
                    token_hash=hash_token(raw_token),
                    expires_at=utcnow() + timedelta(hours=1),
                )
            )
            db.session.commit()
            assert reset_password_with_token(raw_token, "LegacyNewPass!999") is True
        elif race_kind == "deletion_request":
            db.session.add(DeletionRequest(user_id=ident.id))
            db.session.flush()
        elif race_kind == "user_deleted":
            db.session.execute(
                text("DELETE FROM users WHERE id = :uid"), {"uid": ident.id}
            )
        elif race_kind == "email_unverified":
            db.session.execute(
                text("UPDATE users SET email_verified = 0 WHERE id = :uid"),
                {"uid": ident.id},
            )
        return ident

    monkeypatch.setattr(jwt_utils, "get_current_user", racing_get_current_user)

    if race_kind == "stale_commit":
        real_commit = db.session.commit
        failed_once = False

        def stale_commit():
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise StaleDataError("concurrently deleted")
            return real_commit()

        monkeypatch.setattr(db.session, "commit", stale_commit)
    elif race_kind == "deleted_before_serialize":
        real_commit = db.session.commit
        deleted_once = False

        def commit_then_delete():
            nonlocal deleted_once
            result = real_commit()
            if not deleted_once:
                deleted_once = True
                db.session.execute(
                    text("DELETE FROM users WHERE id = :uid"), {"uid": user}
                )
                real_commit()
            return result

        monkeypatch.setattr(db.session, "commit", commit_then_delete)

    res = client.patch(
        "/profile",
        json={"profile_icon": "dog", "email": "legacy-race@example.test"},
        headers=_jwt_headers(user),
    )
    assert res.status_code == 401
    if race_kind != "deleted_before_serialize":
        assert sent_emails == []
        if race_kind != "user_deleted":
            with app.app_context():
                persisted = db.session.get(User, user)
                assert persisted.email == "existing@example.test"
                assert persisted.profile_icon == "cat"


@pytest.mark.parametrize("race_kind", ["session_deleted", "password_hash_changed"])
def test_legacy_patch_profile_cookie_rechecks_session_under_lock(
    client, app, user, monkeypatch, race_kind
):
    from cards_accounts import jwt_utils

    signed = sign_in(client)
    csrf = signed.json["csrf_token"]
    sent_emails = []
    monkeypatch.setattr(
        "cards_accounts.auth_routes.send_verification_email",
        lambda *args: sent_emails.append(args),
    )
    real_get_current_user = jwt_utils.get_current_user

    def racing_get_current_user():
        ident = real_get_current_user()
        assert ident is not None
        if race_kind == "session_deleted":
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": ident.id},
            )
        elif race_kind == "password_hash_changed":
            db.session.execute(
                text("UPDATE users SET password_hash = :ph WHERE id = :uid"),
                {"ph": hash_password("CookieRacePass!999"), "uid": ident.id},
            )
        return ident

    monkeypatch.setattr(jwt_utils, "get_current_user", racing_get_current_user)
    res = client.patch(
        "/profile",
        json={"profile_icon": "dog", "email": "cookie-race@example.test"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )
    assert res.status_code == 401
    assert sent_emails == []
    with app.app_context():
        persisted = db.session.get(User, user)
        assert persisted.email == "existing@example.test"
        assert persisted.profile_icon == "cat"


def test_delete_account_reloads_stale_identity_map_user_under_lock(app, user):
    from cards_accounts.deletions import delete_account

    new_hash = hash_password("BrandNewPassword!999")
    with app.app_context():
        # Keep a strong reference to the ORM User in db.session's unexpired identity map.
        cached = db.session.get(User, user)
        assert cached is not None
        old_hash = cached.password_hash
        db.session.execute(
            text(
                "UPDATE users SET password_hash = :ph, auth_version = auth_version + 1 "
                "WHERE id = :uid"
            ),
            {"ph": new_hash, "uid": user},
        )
        assert cached.password_hash == old_hash
        result = delete_account(user, PASSWORD)
        assert result.deleted is False
        assert result.status_code == 401
        assert DeletionRequest.query.filter_by(user_id=user).first() is None
        assert db.session.get(User, user) is not None


@pytest.mark.parametrize(
    "race_kind",
    [
        "password_reset_stale_identity_map",
        "password_hash_changed",
        "logout",
        "email_change_same_session",
        "email_change_revoked_sessions",
        "expired_session",
        "deletion_request",
        "user_deleted",
        "stale_commit",
        "object_deleted_commit",
    ],
)
def test_account_delete_rejects_stale_identity_map_and_concurrent_revocation(
    client, app, user, monkeypatch, race_kind
):
    from cards_accounts import account_routes

    sign_in(client)
    game_calls = []
    monkeypatch.setattr(
        "cards_accounts.deletions.call_game",
        lambda *args, **kwargs: game_calls.append(args),
    )

    real_session_user = account_routes.session_user
    new_hash = hash_password("ConcurrentResetPass!999")

    def racing_session_user():
        loaded = real_session_user()
        assert loaded is not None
        # loaded remains referenced in db.session's unexpired identity map.
        if race_kind == "password_reset_stale_identity_map":
            db.session.execute(
                text(
                    "UPDATE users SET password_hash = :ph, auth_version = auth_version + 1 "
                    "WHERE id = :uid"
                ),
                {"ph": new_hash, "uid": loaded.id},
            )
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": loaded.id},
            )
        elif race_kind == "password_hash_changed":
            db.session.execute(
                text("UPDATE users SET password_hash = :ph WHERE id = :uid"),
                {"ph": new_hash, "uid": loaded.id},
            )
        elif race_kind == "logout":
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": loaded.id},
            )
        elif race_kind == "email_change_same_session":
            db.session.execute(
                text(
                    "UPDATE users SET email_verified = 0, auth_version = auth_version + 1 "
                    "WHERE id = :uid"
                ),
                {"uid": loaded.id},
            )
        elif race_kind == "email_change_revoked_sessions":
            db.session.execute(
                text(
                    "UPDATE users SET email_verified = 0, auth_version = auth_version + 1 "
                    "WHERE id = :uid"
                ),
                {"uid": loaded.id},
            )
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": loaded.id},
            )
        elif race_kind == "expired_session":
            AccountSession.query.filter_by(user_id=loaded.id).update(
                {"expires_at": utcnow() - timedelta(seconds=10)},
                synchronize_session=False,
            )
        elif race_kind == "deletion_request":
            db.session.add(DeletionRequest(user_id=loaded.id))
            db.session.flush()
        elif race_kind == "user_deleted":
            db.session.execute(
                text("DELETE FROM users WHERE id = :uid"), {"uid": loaded.id}
            )
        return loaded

    monkeypatch.setattr(account_routes, "session_user", racing_session_user)

    if race_kind in {"stale_commit", "object_deleted_commit"}:
        real_commit = db.session.commit
        failed_once = False

        def failing_commit():
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                if race_kind == "stale_commit":
                    raise StaleDataError("concurrently deleted")
                raise ObjectDeletedError(None, "concurrently deleted")
            return real_commit()

        monkeypatch.setattr(db.session, "commit", failing_commit)

    res = post(client, "delete", {"password": PASSWORD})
    assert res.status_code == 401
    assert game_calls == []
    with app.app_context():
        assert DeletionRequest.query.filter_by(user_id=user).first() is None
        assert db.session.get(User, user) is not None


@pytest.mark.parametrize(
    "race_kind",
    [
        "logout",
        "email_change",
        "password_reset",
        "expired_session",
        "stale_commit",
    ],
)
def test_legacy_delete_account_cookie_rejects_concurrent_revocation(
    client, app, user, monkeypatch, race_kind
):
    from cards_accounts import jwt_utils

    signed = sign_in(client)
    csrf = signed.json["csrf_token"]
    game_calls = []
    monkeypatch.setattr(
        "cards_accounts.deletions.call_game",
        lambda *args, **kwargs: game_calls.append(args),
    )
    real_get_current_user = jwt_utils.get_current_user
    new_hash = hash_password("LegacyCookieReset!999")

    def racing_get_current_user():
        ident = real_get_current_user()
        assert ident is not None
        if race_kind == "logout":
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": ident.id},
            )
        elif race_kind == "email_change":
            db.session.execute(
                text(
                    "UPDATE users SET email_verified = 0, auth_version = auth_version + 1 "
                    "WHERE id = :uid"
                ),
                {"uid": ident.id},
            )
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": ident.id},
            )
        elif race_kind == "password_reset":
            db.session.execute(
                text(
                    "UPDATE users SET password_hash = :ph, auth_version = auth_version + 1 "
                    "WHERE id = :uid"
                ),
                {"ph": new_hash, "uid": ident.id},
            )
            db.session.execute(
                text("DELETE FROM account_sessions WHERE user_id = :uid"),
                {"uid": ident.id},
            )
        elif race_kind == "expired_session":
            AccountSession.query.filter_by(user_id=ident.id).update(
                {"expires_at": utcnow() - timedelta(seconds=10)},
                synchronize_session=False,
            )
        return ident

    monkeypatch.setattr(jwt_utils, "get_current_user", racing_get_current_user)

    if race_kind == "stale_commit":
        real_commit = db.session.commit
        failed_once = False

        def stale_commit():
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise StaleDataError("concurrently deleted")
            return real_commit()

        monkeypatch.setattr(db.session, "commit", stale_commit)

    res = client.delete(
        "/account",
        json={"password": PASSWORD},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )
    assert res.status_code == 401
    assert game_calls == []
    with app.app_context():
        assert DeletionRequest.query.filter_by(user_id=user).first() is None
        assert db.session.get(User, user) is not None


@pytest.mark.parametrize(
    "race_kind",
    [
        "auth_version_bump",
        "email_unverified",
        "password_reset",
        "deletion_request",
        "user_deleted",
        "stale_commit",
    ],
)
def test_legacy_delete_account_jwt_rejects_concurrent_revocation(
    client, app, user, monkeypatch, race_kind
):
    from cards_accounts import jwt_utils

    game_calls = []
    monkeypatch.setattr(
        "cards_accounts.deletions.call_game",
        lambda *args, **kwargs: game_calls.append(args),
    )
    real_get_current_user = jwt_utils.get_current_user
    new_hash = hash_password("LegacyJwtReset!999")

    def racing_get_current_user():
        ident = real_get_current_user()
        assert ident is not None
        if race_kind == "auth_version_bump":
            db.session.execute(
                text("UPDATE users SET auth_version = auth_version + 1 WHERE id = :uid"),
                {"uid": ident.id},
            )
        elif race_kind == "email_unverified":
            db.session.execute(
                text("UPDATE users SET email_verified = 0 WHERE id = :uid"),
                {"uid": ident.id},
            )
        elif race_kind == "password_reset":
            db.session.execute(
                text(
                    "UPDATE users SET password_hash = :ph, auth_version = auth_version + 1 "
                    "WHERE id = :uid"
                ),
                {"ph": new_hash, "uid": ident.id},
            )
        elif race_kind == "deletion_request":
            db.session.add(DeletionRequest(user_id=ident.id))
            db.session.flush()
        elif race_kind == "user_deleted":
            db.session.execute(
                text("DELETE FROM users WHERE id = :uid"), {"uid": ident.id}
            )
        return ident

    monkeypatch.setattr(jwt_utils, "get_current_user", racing_get_current_user)

    if race_kind == "stale_commit":
        real_commit = db.session.commit
        failed_once = False

        def stale_commit():
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise StaleDataError("concurrently deleted")
            return real_commit()

        monkeypatch.setattr(db.session, "commit", stale_commit)

    res = client.delete(
        "/account",
        json={"password": PASSWORD},
        headers=_jwt_headers(user),
    )
    assert res.status_code == 401
    assert game_calls == []
    with app.app_context():
        assert DeletionRequest.query.filter_by(user_id=user).first() is None
        assert db.session.get(User, user) is not None


def test_reset_password_with_token_reloads_stale_user_auth_version(app, user):
    from cards_accounts.account_security import reset_password_with_token
    from cards_accounts.models import PasswordResetToken

    raw_token = "stale-av-reset-token-123"
    with app.app_context():
        db.session.add(
            PasswordResetToken(
                user_id=user,
                token_hash=hash_token(raw_token),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        db.session.commit()

        # Keep User cached in db.session with auth_version=0 while DB advances to 5.
        cached = db.session.get(User, user)
        assert cached.auth_version == 0
        db.session.execute(
            text("UPDATE users SET auth_version = 5 WHERE id = :uid"),
            {"uid": user},
        )
        assert reset_password_with_token(raw_token, "UpdatedPass!999") is True
        persisted = db.session.get(User, user)
        assert persisted.auth_version == 6


@pytest.mark.parametrize("endpoint", ["/verify-email", "/account/verify-email"])
def test_verify_email_reloads_stale_identity_map_user_under_lock(
    client, app, user, monkeypatch, endpoint
):
    from cards_accounts import account_routes, auth_routes

    raw_token = "stale-verify-token-123"
    with app.app_context():
        u = db.session.get(User, user)
        u.email_verified = False
        u.verification_token = hash_token(raw_token)
        u.verification_expires = utcnow() + timedelta(hours=1)
        db.session.commit()

    stale_refs = []
    if endpoint == "/verify-email":
        real_body = auth_routes._json_body

        def racing_body():
            loaded = db.session.get(User, user)
            stale_refs.append(loaded)
            User.query.filter_by(id=user).update(
                {"verification_expires": utcnow() - timedelta(minutes=5)},
                synchronize_session=False,
            )
            return real_body()

        monkeypatch.setattr(auth_routes, "_json_body", racing_body)
        res = client.post(endpoint, json={"token": raw_token})
    else:
        real_body = account_routes.body

        def racing_body():
            loaded = db.session.get(User, user)
            stale_refs.append(loaded)
            User.query.filter_by(id=user).update(
                {"verification_expires": utcnow() - timedelta(minutes=5)},
                synchronize_session=False,
            )
            return real_body()

        monkeypatch.setattr(account_routes, "body", racing_body)
        res = post(client, "verify-email", {"token": raw_token})

    assert res.status_code == 400
    assert len(stale_refs) == 1
    with app.app_context():
        persisted = db.session.get(User, user)
        assert persisted.email_verified is False


@pytest.mark.parametrize("endpoint", ["/account/login", "/login"])
@pytest.mark.parametrize(
    "race_kind,login_id,expected_status,expected_code",
    [
        ("change_email", "existing_player", 403, "EMAIL_NOT_VERIFIED"),
        ("change_email", "existing@example.test", 401, None),
        ("password_reset", "existing_player", 401, None),
        ("deletion_request", "existing_player", 403, "DELETION_PENDING"),
        ("user_deleted", "existing_player", 401, None),
    ],
)
def test_login_reloads_and_rechecks_under_lock_after_argon2(
    client,
    app,
    user,
    monkeypatch,
    endpoint,
    race_kind,
    login_id,
    expected_status,
    expected_code,
):
    from cards_accounts import account_routes, auth_routes
    from cards_accounts.account_security import change_email, reset_password_with_token
    from cards_accounts.models import PasswordResetToken

    target_mod = account_routes if endpoint == "/account/login" else auth_routes
    real_verify = target_mod.verify_password
    raced = False

    def racing_verify(plain, hashed):
        nonlocal raced
        ok = real_verify(plain, hashed)
        if not raced:
            raced = True
            if race_kind == "change_email":
                row = db.session.get(User, user)
                change_email(row, "newowner@example.test")
                db.session.commit()
            elif race_kind == "password_reset":
                raw_token = f"login-reset-{endpoint}"
                db.session.add(
                    PasswordResetToken(
                        user_id=user,
                        token_hash=hash_token(raw_token),
                        expires_at=utcnow() + timedelta(hours=1),
                    )
                )
                db.session.commit()
                assert reset_password_with_token(raw_token, "RotatedPass!999") is True
            elif race_kind == "deletion_request":
                db.session.add(DeletionRequest(user_id=user))
                db.session.commit()
            elif race_kind == "user_deleted":
                db.session.execute(
                    text("DELETE FROM users WHERE id = :uid"), {"uid": user}
                )
                db.session.commit()
        return ok

    monkeypatch.setattr(target_mod, "verify_password", racing_verify)

    if endpoint == "/account/login":
        res = post(client, "login", {"username": login_id, "password": PASSWORD})
    else:
        res = client.post(endpoint, json={"username": login_id, "password": PASSWORD})

    assert raced is True
    assert res.status_code == expected_status
    if expected_code is not None:
        assert res.json["code"] == expected_code
    assert "user" not in res.json
    assert "token" not in res.json
    assert "newowner@example.test" not in res.get_data(as_text=True)

    with app.app_context():
        assert AccountSession.query.filter_by(user_id=user).count() == 0

    if race_kind == "change_email" and endpoint == "/account/login":
        # Verify the new email; no pre-email-change session may revive.
        with app.app_context():
            u = db.session.get(User, user)
            u.email_verified = True
            u.verification_token = None
            u.verification_expires = None
            db.session.commit()
        assert client.get("/account/session").json["user"] is None


@pytest.mark.parametrize("error_kind", ["integrity", "stale", "deleted"])
def test_account_login_handles_commit_errors_without_500_or_session(
    client, app, user, monkeypatch, error_kind
):
    from cards_accounts import account_sessions

    real_commit = db.session.commit
    failed_once = False

    def failing_commit():
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            if error_kind == "integrity":
                raise IntegrityError(
                    "INSERT", {}, Exception("FOREIGN KEY constraint failed")
                )
            if error_kind == "stale":
                raise StaleDataError("concurrently deleted")
            raise ObjectDeletedError(None, "concurrently deleted")
        return real_commit()

    csrf = client.get("/account/session").json["csrf_token"]
    monkeypatch.setattr(db.session, "commit", failing_commit)
    res = client.post(
        "/account/login",
        json={"username": "existing_player", "password": PASSWORD},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )
    assert failed_once is True
    assert res.status_code == 401
    assert "Set-Cookie" not in res.headers
    with app.app_context():
        assert account_sessions.AccountSession.query.filter_by(user_id=user).count() == 0


def test_account_login_ignores_stale_identity_map_user_from_protect_account(
    client, app, user, monkeypatch
):
    from cards_accounts import account_routes

    signed = sign_in(client)
    csrf = signed.json["csrf_token"]
    new_hash = hash_password("UpdatedOutsideIdentityMap!999")
    real_body = account_routes.body
    updated = False

    def racing_body():
        nonlocal updated
        if not updated:
            updated = True
            # protect_account() has already loaded User into db.session's identity map.
            db.session.execute(
                text("UPDATE users SET password_hash = :ph WHERE id = :uid"),
                {"ph": new_hash, "uid": user},
            )
            db.session.commit()
        return real_body()

    monkeypatch.setattr(account_routes, "body", racing_body)
    res = client.post(
        "/account/login",
        json={"username": "existing_player", "password": PASSWORD},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )
    assert updated is True
    assert res.status_code == 401


@pytest.mark.parametrize("endpoint", ["/account/forgot-password", "/forgot-password"])
@pytest.mark.parametrize(
    "race_kind",
    [
        "change_email",
        "deletion_request",
        "fk_integrity_on_commit",
        "stale_on_commit",
        "deleted_after_commit",
    ],
)
def test_forgot_password_locks_user_and_guards_email_change_and_deletion_races(
    client, app, user, monkeypatch, endpoint, race_kind
):
    from cards_accounts import account_routes, auth_routes
    from cards_accounts.account_security import change_email
    from cards_accounts.models import PasswordResetToken

    sent = []
    if endpoint == "/account/forgot-password":
        monkeypatch.setattr(
            account_routes,
            "send_account_email",
            lambda recipient, token, kind: sent.append((recipient, token, kind)),
        )
    else:
        monkeypatch.setattr(
            auth_routes,
            "send_password_reset_email",
            lambda recipient, token: sent.append((recipient, token, "reset")),
        )

    csrf = None
    if endpoint == "/account/forgot-password":
        csrf = client.get("/account/session").json["csrf_token"]

    stale_refs = []
    commit_hook_fired = False
    if race_kind in {"change_email", "deletion_request"}:
        if endpoint == "/account/forgot-password":
            real_body = account_routes.body

            def racing_body():
                stale_refs.append(db.session.get(User, user))
                if race_kind == "change_email":
                    User.query.filter_by(id=user).update(
                        {
                            "email": "moved@example.test",
                            "email_verified": False,
                        },
                        synchronize_session=False,
                    )
                else:
                    db.session.add(DeletionRequest(user_id=user))
                    db.session.flush()
                return real_body()

            monkeypatch.setattr(account_routes, "body", racing_body)
        else:
            real_body = auth_routes._json_body

            def racing_body():
                stale_refs.append(db.session.get(User, user))
                if race_kind == "change_email":
                    User.query.filter_by(id=user).update(
                        {
                            "email": "moved@example.test",
                            "email_verified": False,
                        },
                        synchronize_session=False,
                    )
                else:
                    db.session.add(DeletionRequest(user_id=user))
                    db.session.flush()
                return real_body()

            monkeypatch.setattr(auth_routes, "_json_body", racing_body)
    elif race_kind in {"fk_integrity_on_commit", "stale_on_commit"}:
        real_commit = db.session.commit

        def failing_commit():
            nonlocal commit_hook_fired
            if not commit_hook_fired:
                commit_hook_fired = True
                if race_kind == "fk_integrity_on_commit":
                    raise IntegrityError(
                        "INSERT", {}, Exception("FOREIGN KEY constraint failed")
                    )
                raise StaleDataError("concurrently deleted")
            return real_commit()

        monkeypatch.setattr(db.session, "commit", failing_commit)
    elif race_kind == "deleted_after_commit":
        real_commit = db.session.commit

        def commit_then_delete():
            nonlocal commit_hook_fired
            result = real_commit()
            if not commit_hook_fired:
                commit_hook_fired = True
                db.session.execute(
                    text("DELETE FROM password_reset_tokens WHERE user_id = :uid"),
                    {"uid": user},
                )
                db.session.execute(
                    text("DELETE FROM users WHERE id = :uid"), {"uid": user}
                )
                real_commit()
            return result

        monkeypatch.setattr(db.session, "commit", commit_then_delete)

    if endpoint == "/account/forgot-password":
        res = client.post(
            endpoint,
            json={"email": "existing@example.test"},
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
        )
    else:
        res = client.post(endpoint, json={"email": "existing@example.test"})

    assert res.status_code == 200
    if race_kind in {"fk_integrity_on_commit", "stale_on_commit", "deleted_after_commit"}:
        assert commit_hook_fired is True
    if race_kind == "deleted_after_commit":
        assert len(sent) == 1
        assert sent[0][0] == "existing@example.test"
    else:
        assert sent == []
        with app.app_context():
            assert PasswordResetToken.query.filter_by(user_id=user).count() == 0

    if race_kind == "change_email":
        assert len(stale_refs) == 1
        # Also verify change_email() + reset_password cannot be hijacked.
        with app.app_context():
            row = db.session.get(User, user)
            assert row.email == "existing@example.test"
            change_email(row, "actualnew@example.test")
            db.session.commit()


@pytest.mark.parametrize(
    "endpoint", ["/account/resend-verification", "/resend-verification"]
)
@pytest.mark.parametrize(
    "race_kind",
    [
        "verify_email",
        "change_email",
        "deletion_request",
        "stale_on_commit",
        "object_deleted_on_commit",
        "deleted_after_commit",
    ],
)
def test_resend_verification_locks_user_and_guards_verify_and_deletion_races(
    client, app, user, monkeypatch, endpoint, race_kind
):
    from cards_accounts import account_routes, auth_routes

    with app.app_context():
        u = db.session.get(User, user)
        u.email_verified = False
        u.verification_token = hash_token("initial-verify-token")
        u.verification_expires = utcnow() + timedelta(hours=1)
        db.session.commit()

    sent = []
    if endpoint == "/account/resend-verification":
        monkeypatch.setattr(
            account_routes,
            "send_account_email",
            lambda recipient, token, kind: sent.append((recipient, token, kind)),
        )
    else:
        monkeypatch.setattr(
            auth_routes,
            "send_verification_email",
            lambda recipient, token: sent.append((recipient, token, "verify")),
        )

    csrf = None
    if endpoint == "/account/resend-verification":
        csrf = client.get("/account/session").json["csrf_token"]

    stale_refs = []
    commit_hook_fired = False
    if race_kind in {"verify_email", "change_email", "deletion_request"}:
        target_mod = (
            account_routes if endpoint == "/account/resend-verification" else auth_routes
        )
        attr = "body" if endpoint == "/account/resend-verification" else "_json_body"
        real_body = getattr(target_mod, attr)

        def racing_body():
            stale_refs.append(db.session.get(User, user))
            if race_kind == "verify_email":
                User.query.filter_by(id=user).update(
                    {
                        "email_verified": True,
                        "verification_token": None,
                        "verification_expires": None,
                    },
                    synchronize_session=False,
                )
            elif race_kind == "change_email":
                User.query.filter_by(id=user).update(
                    {"email": "changed-unverified@example.test"},
                    synchronize_session=False,
                )
            else:
                db.session.add(DeletionRequest(user_id=user))
                db.session.flush()
            return real_body()

        monkeypatch.setattr(target_mod, attr, racing_body)
    elif race_kind in {"stale_on_commit", "object_deleted_on_commit"}:
        real_commit = db.session.commit

        def failing_commit():
            nonlocal commit_hook_fired
            if not commit_hook_fired:
                commit_hook_fired = True
                if race_kind == "stale_on_commit":
                    raise StaleDataError("concurrently deleted")
                raise ObjectDeletedError(None, "concurrently deleted")
            return real_commit()

        monkeypatch.setattr(db.session, "commit", failing_commit)
    elif race_kind == "deleted_after_commit":
        real_commit = db.session.commit

        def commit_then_delete():
            nonlocal commit_hook_fired
            result = real_commit()
            if not commit_hook_fired:
                commit_hook_fired = True
                db.session.execute(
                    text("DELETE FROM users WHERE id = :uid"), {"uid": user}
                )
                real_commit()
            return result

        monkeypatch.setattr(db.session, "commit", commit_then_delete)

    if endpoint == "/account/resend-verification":
        res = client.post(
            endpoint,
            json={"email": "existing@example.test"},
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
        )
    else:
        res = client.post(endpoint, json={"email": "existing@example.test"})

    assert res.status_code == 200
    if race_kind in {
        "stale_on_commit",
        "object_deleted_on_commit",
        "deleted_after_commit",
    }:
        assert commit_hook_fired is True
    if race_kind == "deleted_after_commit":
        assert len(sent) == 1
        assert sent[0][0] == "existing@example.test"
    else:
        assert sent == []
        with app.app_context():
            persisted = db.session.get(User, user)
            assert persisted.verification_token == hash_token("initial-verify-token")


def test_legacy_register_and_verify_email_do_not_read_orm_user_post_commit(
    client, app, monkeypatch
):
    sent = []
    monkeypatch.setattr(
        "cards_accounts.auth_routes.send_verification_email",
        lambda recipient, token: sent.append((recipient, token)),
    )
    real_commit = db.session.commit
    delete_after_next_commit = True

    def commit_then_delete_newest():
        nonlocal delete_after_next_commit
        result = real_commit()
        if delete_after_next_commit:
            delete_after_next_commit = False
            db.session.execute(text("DELETE FROM users"))
            real_commit()
        return result

    monkeypatch.setattr(db.session, "commit", commit_then_delete_newest)
    reg = client.post(
        "/register",
        json={
            "username": "postcommit_reg",
            "email": "postcommit@example.test",
            "password": PASSWORD,
        },
    )
    assert reg.status_code == 201
    assert reg.json["user"]["username"] == "postcommit_reg"
    assert len(sent) == 1

    with app.app_context():
        u = User(
            username="postcommit_ver",
            email="postcommit-ver@example.test",
            password_hash=hash_password(PASSWORD),
            email_verified=False,
            verification_token=hash_token("postcommit-tok"),
            verification_expires=utcnow() + timedelta(hours=1),
        )
        db.session.add(u)
        real_commit()

    delete_after_next_commit = True
    ver = client.post("/verify-email", json={"token": "postcommit-tok"})
    assert ver.status_code == 200
    assert ver.json["user"]["email_verified"] is True


def test_legacy_jwt_rejects_boolean_auth_version_and_unverified_user(client, app, user):
    bool_token = jwt.encode(
        {"sub": str(user), "av": False}, SECRET, algorithm="HS256"
    )
    res = client.post(
        "/_internal/accounts/v1/legacy",
        json={"token": bool_token},
        headers=private_headers(),
    )
    assert res.status_code == 200
    assert res.json["user"] is None

    with app.app_context():
        u = db.session.get(User, user)
        u.email_verified = False
        db.session.commit()

    valid_token = jwt.encode({"sub": str(user), "av": 0}, SECRET, algorithm="HS256")
    res_unverified = client.post(
        "/_internal/accounts/v1/legacy",
        json={"token": valid_token},
        headers=private_headers(),
    )
    assert res_unverified.status_code == 200
    assert res_unverified.json["user"] is None
    assert client.get("/me", headers=_jwt_headers(user)).status_code == 401
