"""Tests for .shmem.dev subdomain SSO cookie and extra allowed origins."""

from datetime import timedelta

import pytest
from cards_accounts import create_app
from cards_accounts.account_sessions import AccountSession, fingerprint
from cards_accounts.auth_utils import hash_password
from cards_accounts.email_utils import hash_token
from cards_accounts.extensions import db
from cards_accounts.models import PasswordResetToken, User
from cards_accounts.schema import upgrade_schema
from cards_accounts.time_utils import utcnow


def _extract_cookie(headers, name):
    for header in headers.getlist("Set-Cookie"):
        if header.startswith(f"{name}="):
            return header.split(f"{name}=", 1)[1].split(";", 1)[0]
    raise AssertionError(f"Missing Set-Cookie for {name}: {headers.getlist('Set-Cookie')}")


def _assert_host_cookie_deleted(headers):
    cookies = headers.getlist("Set-Cookie")
    matches = [
        c
        for c in cookies
        if c.startswith("__Host-cards_session=;") and "Max-Age=0" in c
    ]
    assert matches, f"Expected __Host-cards_session deletion in {cookies}"
    assert all("Domain=" not in c for c in matches)


def _create_user(app, username, email, password="StrongPassword123!"):
    with app.app_context():
        user = User(
            username=username,
            email=email,
            password_hash=hash_password(password),
            email_verified=True,
        )
        db.session.add(user)
        db.session.commit()
        return user.id


def _sign_in_client(client, username="familyuser", password="StrongPassword123!", base_url="https://cards.shmem.dev"):
    sess = client.get("/account/session", base_url=base_url)
    csrf = sess.get_json()["csrf_token"]
    login = client.post(
        "/account/login",
        base_url=base_url,
        json={"username": username, "password": password},
        headers={"Origin": base_url, "X-CSRF-Token": csrf},
    )
    assert login.status_code == 200
    token = _extract_cookie(login.headers, "__Secure-cards_session")
    return token, login.get_json()["csrf_token"]


def _sign_in_and_get_token(app, username="familyuser", password="StrongPassword123!", base_url="https://cards.shmem.dev"):
    return _sign_in_client(app.test_client(), username=username, password=password, base_url=base_url)


def _make_sso_app(tmp_path, **overrides):
    config = {
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{(tmp_path / 'accounts.sqlite').as_posix()}",
        "TESTING": True,
        "JWT_SECRET": "j" * 40,
        "CARDS_PUBLIC_URL": "https://cards.shmem.dev",
        "CARDS_COOKIE_DOMAIN": ".shmem.dev",
        "CARDS_EXTRA_ORIGINS": "https://score.shmem.dev",
        "REQUIRE_GAME_PEERS": False,
        "INTERNAL_CLIENTS": {
            "score-game": {
                "token": "t" * 40,
                "scopes": ["sessions.validate", "profiles.read"],
            }
        },
        "GAME_SERVICES": {},
    }
    config.update(overrides)
    app = create_app(config)
    with app.app_context():
        upgrade_schema()
        user = User(
            username="familyuser",
            email="family@shmem.dev",
            password_hash=hash_password("StrongPassword123!"),
            email_verified=True,
        )
        db.session.add(user)
        db.session.commit()
    return app


def test_subdomain_sso_cookie_shared_between_cards_and_score(tmp_path):
    app = _make_sso_app(tmp_path)
    client = app.test_client()

    # Visit cards.shmem.dev -> receives __Secure-cards_session scoped to shmem.dev
    sess = client.get("/account/session", base_url="https://cards.shmem.dev")
    assert sess.status_code == 200
    set_cookie = sess.headers.get("Set-Cookie", "")
    assert "__Secure-cards_session=" in set_cookie
    assert "Domain=shmem.dev" in set_cookie
    assert "Secure" in set_cookie
    csrf = sess.get_json()["csrf_token"]

    # Login from https://score.shmem.dev succeeds when listed in CARDS_EXTRA_ORIGINS
    login = client.post(
        "/account/login",
        base_url="https://score.shmem.dev",
        json={"username": "familyuser", "password": "StrongPassword123!"},
        headers={
            "Origin": "https://score.shmem.dev",
            "X-CSRF-Token": csrf,
        },
    )
    assert login.status_code == 200
    assert login.get_json()["user"]["name"] == "familyuser"

    # Visiting cards.shmem.dev in the same browser is automatically signed in (SSO!)
    cards_check = client.get("/account/session", base_url="https://cards.shmem.dev")
    assert cards_check.status_code == 200
    assert cards_check.get_json()["user"]["name"] == "familyuser"

    # Unlisted origin is still rejected
    bad = client.post(
        "/account/logout",
        base_url="https://cards.shmem.dev",
        json={},
        headers={
            "Origin": "https://evil.example.com",
            "X-CSRF-Token": login.get_json()["csrf_token"],
        },
    )
    assert bad.status_code == 403


def test_legacy_host_cookie_is_accepted_during_sso_rollout(tmp_path):
    app = _make_sso_app(tmp_path)
    client = app.test_client()

    sess = client.get("/account/session", base_url="https://cards.shmem.dev")
    csrf = sess.get_json()["csrf_token"]
    login = client.post(
        "/account/login",
        base_url="https://cards.shmem.dev",
        json={"username": "familyuser", "password": "StrongPassword123!"},
        headers={"Origin": "https://cards.shmem.dev", "X-CSRF-Token": csrf},
    )
    assert login.status_code == 200
    raw_token = login.headers.get("Set-Cookie").split("__Secure-cards_session=", 1)[1].split(";", 1)[0]

    # Fresh client sends ONLY the legacy __Host-cards_session cookie
    legacy_client = app.test_client()
    legacy_client.set_cookie("__Host-cards_session", raw_token, domain="cards.shmem.dev")
    res = legacy_client.get("/account/session", base_url="https://cards.shmem.dev")
    assert res.status_code == 200
    assert res.get_json()["user"]["name"] == "familyuser"
    # Visiting cards.shmem.dev promotes the legacy cookie to .shmem.dev SSO and clears __Host-
    cookies = res.headers.getlist("Set-Cookie")
    assert any("__Secure-cards_session=" in c and "Domain=shmem.dev" in c for c in cookies)
    assert any("__Host-cards_session=;" in c and "Max-Age=0" in c for c in cookies)
    # Subsequent visit to score.shmem.dev is automatically signed in
    score_res = legacy_client.get("/account/session", base_url="https://score.shmem.dev")
    assert score_res.status_code == 200
    assert score_res.get_json()["user"]["name"] == "familyuser"


def test_cookie_domain_must_match_public_url(tmp_path):
    with pytest.raises(ValueError, match="CARDS_COOKIE_DOMAIN"):
        _make_sso_app(tmp_path, CARDS_COOKIE_DOMAIN=".otherdomain.com")


def test_anonymous_secure_cookie_does_not_shadow_signed_in_legacy_host_cookie(tmp_path):
    app = _make_sso_app(tmp_path)
    alice_legacy_token, alice_csrf = _sign_in_and_get_token(app)

    # Browser already holds Alice's pre-rollout __Host-cards_session on cards.shmem.dev
    browser = app.test_client()
    browser.set_cookie(
        "__Host-cards_session",
        alice_legacy_token,
        domain="cards.shmem.dev",
        secure=True,
    )

    # Alice visits score.shmem.dev first; host-only cookie is not sent, so score
    # mints an anonymous __Secure-cards_session scoped to .shmem.dev.
    score_anon = browser.get("/account/session", base_url="https://score.shmem.dev")
    assert score_anon.status_code == 200
    assert score_anon.get_json()["user"] is None
    anon_token = _extract_cookie(score_anon.headers, "__Secure-cards_session")

    # Internal session validation when both cookies arrive also recognizes Alice.
    internal = browser.post(
        "/_internal/accounts/v1/session",
        base_url="https://cards.shmem.dev",
        headers={
            "X-Cards-Service": "score-game",
            "Authorization": f"Bearer {'t' * 40}",
            "Origin": "https://cards.shmem.dev",
            "X-CSRF-Token": alice_csrf,
        },
    )
    assert internal.status_code == 200
    assert internal.get_json()["user"]["username"] == "familyuser"
    assert internal.get_json()["valid_csrf"] is True

    # Visiting cards.shmem.dev sends BOTH cookies: Alice stays signed in,
    # legacy session is promoted to __Secure-cards_session, __Host- is cleared,
    # and the replaced anonymous DB row is revoked.
    cards_res = browser.get("/account/session", base_url="https://cards.shmem.dev")
    assert cards_res.status_code == 200
    assert cards_res.get_json()["user"]["name"] == "familyuser"
    assert cards_res.get_json()["csrf_token"] == alice_csrf
    promoted_token = _extract_cookie(cards_res.headers, "__Secure-cards_session")
    assert promoted_token == alice_legacy_token
    assert any(
        c.startswith("__Secure-cards_session=") and "Domain=shmem.dev" in c
        for c in cards_res.headers.getlist("Set-Cookie")
    )
    _assert_host_cookie_deleted(cards_res.headers)

    with app.app_context():
        assert db.session.get(AccountSession, fingerprint(anon_token)) is None
        assert db.session.get(AccountSession, fingerprint(alice_legacy_token)) is not None

    # Subsequent visit to score.shmem.dev is automatically signed in as Alice.
    score_signed = browser.get("/account/session", base_url="https://score.shmem.dev")
    assert score_signed.status_code == 200
    assert score_signed.get_json()["user"]["name"] == "familyuser"


@pytest.mark.parametrize("stale_kind", ["expired", "revoked", "unknown"])
def test_stale_secure_cookie_promotes_valid_legacy_host_cookie(tmp_path, stale_kind):
    app = _make_sso_app(tmp_path)
    alice_legacy_token, _ = _sign_in_and_get_token(app)

    browser = app.test_client()
    if stale_kind == "unknown":
        stale_secure_token = "unknown-stale-secure-token-123456"
        browser.set_cookie(
            "__Secure-cards_session",
            stale_secure_token,
            domain="cards.shmem.dev",
            secure=True,
        )
    else:
        stale_secure_token, _ = _sign_in_client(
            browser, base_url="https://score.shmem.dev"
        )
        with app.app_context():
            row = db.session.get(AccountSession, fingerprint(stale_secure_token))
            if stale_kind == "expired":
                row.expires_at = utcnow() - timedelta(minutes=5)
            else:
                db.session.delete(row)
            db.session.commit()

    browser.set_cookie(
        "__Host-cards_session",
        alice_legacy_token,
        domain="cards.shmem.dev",
        secure=True,
    )

    res = browser.get("/account/session", base_url="https://cards.shmem.dev")
    assert res.status_code == 200
    assert res.get_json()["user"]["name"] == "familyuser"
    assert _extract_cookie(res.headers, "__Secure-cards_session") == alice_legacy_token
    _assert_host_cookie_deleted(res.headers)

    with app.app_context():
        assert db.session.get(AccountSession, fingerprint(stale_secure_token)) is None
        assert db.session.get(AccountSession, fingerprint(alice_legacy_token)) is not None

    score_res = browser.get("/account/session", base_url="https://score.shmem.dev")
    assert score_res.status_code == 200
    assert score_res.get_json()["user"]["name"] == "familyuser"


def test_authenticated_secure_cookie_clears_and_revokes_legacy_host_cookie(tmp_path):
    app = _make_sso_app(tmp_path)
    _create_user(app, "bobuser", "bob@shmem.dev")
    alice_legacy_token, _ = _sign_in_and_get_token(app, username="familyuser")

    browser = app.test_client()
    browser.set_cookie(
        "__Host-cards_session",
        alice_legacy_token,
        domain="cards.shmem.dev",
        secure=True,
    )

    # Bob signs in on score.shmem.dev -> receives fresh __Secure-cards_session.
    score_sess = browser.get("/account/session", base_url="https://score.shmem.dev")
    bob_login = browser.post(
        "/account/login",
        base_url="https://score.shmem.dev",
        json={"username": "bobuser", "password": "StrongPassword123!"},
        headers={
            "Origin": "https://score.shmem.dev",
            "X-CSRF-Token": score_sess.get_json()["csrf_token"],
        },
    )
    assert bob_login.status_code == 200
    bob_token = _extract_cookie(bob_login.headers, "__Secure-cards_session")
    bob_csrf = bob_login.get_json()["csrf_token"]

    # Bob visits cards.shmem.dev while both Bob's fresh __Secure- and Alice's __Host-
    # are sent: stays signed in as Bob, deletes __Host- from browser even though
    # __Secure- does not need re-issuing, and revokes Alice's DB row.
    cards_res = browser.get("/account/session", base_url="https://cards.shmem.dev")
    assert cards_res.status_code == 200
    assert cards_res.get_json()["user"]["name"] == "bobuser"
    _assert_host_cookie_deleted(cards_res.headers)

    with app.app_context():
        assert db.session.get(AccountSession, fingerprint(alice_legacy_token)) is None
        assert db.session.get(AccountSession, fingerprint(bob_token)) is not None

    # Bob logs out on score.shmem.dev and the resulting anonymous session expires.
    bob_logout = browser.post(
        "/account/logout",
        base_url="https://score.shmem.dev",
        json={},
        headers={
            "Origin": "https://score.shmem.dev",
            "X-CSRF-Token": bob_csrf,
        },
    )
    assert bob_logout.status_code == 200
    anon_after_logout = _extract_cookie(bob_logout.headers, "__Secure-cards_session")
    with app.app_context():
        row = db.session.get(AccountSession, fingerprint(anon_after_logout))
        row.expires_at = utcnow() - timedelta(minutes=1)
        db.session.commit()

    # Visiting cards.shmem.dev remains signed out (Alice is never resurrected).
    after_expiry = browser.get("/account/session", base_url="https://cards.shmem.dev")
    assert after_expiry.status_code == 200
    assert after_expiry.get_json()["user"] is None

    # Even replaying Alice's captured __Host- cookie cannot resurrect her session.
    replay = app.test_client()
    replay.set_cookie(
        "__Host-cards_session",
        alice_legacy_token,
        domain="cards.shmem.dev",
        secure=True,
    )
    replay_res = replay.get("/account/session", base_url="https://cards.shmem.dev")
    assert replay_res.status_code == 200
    assert replay_res.get_json()["user"] is None


def test_explicit_logout_with_both_cookies_revokes_both_db_rows_and_clears_legacy(
    tmp_path,
):
    app = _make_sso_app(tmp_path)
    _create_user(app, "bobuser", "bob@shmem.dev")
    alice_legacy_token, _ = _sign_in_and_get_token(app, username="familyuser")

    browser = app.test_client()
    bob_secure_token, bob_csrf = _sign_in_client(
        browser, username="bobuser", base_url="https://score.shmem.dev"
    )
    browser.set_cookie(
        "__Host-cards_session",
        alice_legacy_token,
        domain="cards.shmem.dev",
        secure=True,
    )

    logout = browser.post(
        "/account/logout",
        base_url="https://cards.shmem.dev",
        json={},
        headers={
            "Origin": "https://cards.shmem.dev",
            "X-CSRF-Token": bob_csrf,
        },
    )
    assert logout.status_code == 200
    assert logout.get_json()["user"] is None
    new_anon_token = _extract_cookie(logout.headers, "__Secure-cards_session")
    assert new_anon_token != bob_secure_token
    assert new_anon_token != alice_legacy_token
    _assert_host_cookie_deleted(logout.headers)

    with app.app_context():
        assert db.session.get(AccountSession, fingerprint(bob_secure_token)) is None
        assert db.session.get(AccountSession, fingerprint(alice_legacy_token)) is None
        new_row = db.session.get(AccountSession, fingerprint(new_anon_token))
        assert new_row is not None and new_row.user_id is None


def test_anonymous_legacy_host_cookie_is_swept_or_promoted(tmp_path):
    app = _make_sso_app(tmp_path)

    c2 = app.test_client()
    r2 = c2.get("/account/session", base_url="https://cards.shmem.dev")
    anon_legacy = _extract_cookie(r2.headers, "__Secure-cards_session")

    # Case 1: Both anonymous cookies present -> keep __Secure-, revoke and delete __Host-.
    dual = app.test_client()
    r1 = dual.get("/account/session", base_url="https://score.shmem.dev")
    anon_primary = _extract_cookie(r1.headers, "__Secure-cards_session")
    anon_primary_csrf = r1.get_json()["csrf_token"]
    dual.set_cookie(
        "__Host-cards_session", anon_legacy, domain="cards.shmem.dev", secure=True
    )
    dual_res = dual.get("/account/session", base_url="https://cards.shmem.dev")
    assert dual_res.status_code == 200
    assert dual_res.get_json()["user"] is None
    assert dual_res.get_json()["csrf_token"] == anon_primary_csrf
    _assert_host_cookie_deleted(dual_res.headers)
    with app.app_context():
        assert db.session.get(AccountSession, fingerprint(anon_legacy)) is None
        assert db.session.get(AccountSession, fingerprint(anon_primary)) is not None

    # Case 2: Only anonymous __Host- cookie present -> promote to __Secure- and delete __Host-.
    c3 = app.test_client()
    r3 = c3.get("/account/session", base_url="https://cards.shmem.dev")
    solo_legacy = _extract_cookie(r3.headers, "__Secure-cards_session")
    solo_legacy_csrf = r3.get_json()["csrf_token"]

    solo = app.test_client()
    solo.set_cookie(
        "__Host-cards_session", solo_legacy, domain="cards.shmem.dev", secure=True
    )
    solo_res = solo.get("/account/session", base_url="https://cards.shmem.dev")
    assert solo_res.status_code == 200
    assert solo_res.get_json()["user"] is None
    assert solo_res.get_json()["csrf_token"] == solo_legacy_csrf
    assert _extract_cookie(solo_res.headers, "__Secure-cards_session") == solo_legacy
    _assert_host_cookie_deleted(solo_res.headers)


def test_login_delete_and_password_reset_revoke_and_clear_legacy_host_cookie(
    tmp_path, monkeypatch
):
    app = _make_sso_app(tmp_path)
    bob_id = _create_user(app, "bobuser", "bob@shmem.dev")
    monkeypatch.setattr(
        "cards_accounts.deletions.call_game",
        lambda game, op, data: {
            "version": 1,
            "deleted": True,
            "request_id": data["request_id"],
        },
    )

    # 1) Login while a legacy __Host- cookie is also present.
    alice_legacy_1, _ = _sign_in_and_get_token(app, username="familyuser")
    login_client = app.test_client()
    login_client.get("/account/session", base_url="https://score.shmem.dev")
    login_client.set_cookie(
        "__Host-cards_session", alice_legacy_1, domain="cards.shmem.dev", secure=True
    )
    # CSRF from alice_legacy_1 because anonymous __Secure- defers to signed-in __Host-
    with app.app_context():
        cards_sess_csrf = db.session.get(
            AccountSession, fingerprint(alice_legacy_1)
        ).csrf_token
    login_res = login_client.post(
        "/account/login",
        base_url="https://cards.shmem.dev",
        json={"username": "bobuser", "password": "StrongPassword123!"},
        headers={
            "Origin": "https://cards.shmem.dev",
            "X-CSRF-Token": cards_sess_csrf,
        },
    )
    assert login_res.status_code == 200
    assert login_res.get_json()["user"]["name"] == "bobuser"
    _assert_host_cookie_deleted(login_res.headers)
    with app.app_context():
        assert db.session.get(AccountSession, fingerprint(alice_legacy_1)) is None

    # 2) Password reset while a legacy __Host- cookie is also present.
    alice_legacy_2, _ = _sign_in_and_get_token(app, username="familyuser")
    raw_reset_token = "reset-token-for-bob-dual-cookie-test"
    with app.app_context():
        db.session.add(
            PasswordResetToken(
                user_id=bob_id,
                token_hash=hash_token(raw_reset_token),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        db.session.commit()
    reset_client = app.test_client()
    bob_secure_token, bob_csrf = _sign_in_client(
        reset_client, username="bobuser", base_url="https://score.shmem.dev"
    )
    reset_client.set_cookie(
        "__Host-cards_session", alice_legacy_2, domain="cards.shmem.dev", secure=True
    )
    reset_res = reset_client.post(
        "/account/reset-password",
        base_url="https://cards.shmem.dev",
        json={"token": raw_reset_token, "password": "NewStrongPassword456!"},
        headers={"Origin": "https://cards.shmem.dev", "X-CSRF-Token": bob_csrf},
    )
    assert reset_res.status_code == 200
    _assert_host_cookie_deleted(reset_res.headers)
    with app.app_context():
        assert db.session.get(AccountSession, fingerprint(bob_secure_token)) is None
        assert db.session.get(AccountSession, fingerprint(alice_legacy_2)) is None

    # 3) Account deletion while a legacy __Host- cookie is also present.
    alice_legacy_3, _ = _sign_in_and_get_token(app, username="familyuser")
    del_client = app.test_client()
    bob_secure_token_2, bob_csrf_2 = _sign_in_client(
        del_client,
        username="bobuser",
        password="NewStrongPassword456!",
        base_url="https://score.shmem.dev",
    )
    del_client.set_cookie(
        "__Host-cards_session", alice_legacy_3, domain="cards.shmem.dev", secure=True
    )
    del_res = del_client.post(
        "/account/delete",
        base_url="https://cards.shmem.dev",
        json={"password": "NewStrongPassword456!"},
        headers={"Origin": "https://cards.shmem.dev", "X-CSRF-Token": bob_csrf_2},
    )
    assert del_res.status_code == 200
    assert del_res.get_json()["user"] is None
    _assert_host_cookie_deleted(del_res.headers)
    with app.app_context():
        assert db.session.get(AccountSession, fingerprint(bob_secure_token_2)) is None
        assert db.session.get(AccountSession, fingerprint(alice_legacy_3)) is None
