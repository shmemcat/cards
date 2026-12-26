"""Tests for .shmem.dev subdomain SSO cookie and extra allowed origins."""

import pytest
from cards_accounts import create_app
from cards_accounts.auth_utils import hash_password
from cards_accounts.extensions import db
from cards_accounts.models import User
from cards_accounts.schema import upgrade_schema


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
