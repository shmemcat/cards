import http.client
import io
import json
import urllib.error

import pytest

from cards_accounts.deletions import DeletionRequest
from cards_accounts.game_client import call_game, GameUnavailable
from tests.conftest import PASSWORD, post, sign_in


@pytest.mark.parametrize(
    "payload",
    [b"invalid", b"[]", b'{"version":true}', b'{"version":2}', b"x" * 65537],
    ids=["json", "array", "boolean-version", "future-version", "oversized"],
)
def test_game_callback_rejects_invalid_contract(app, monkeypatch, payload):
    app.config["GAME_SERVICES"] = {
        "hearts": {"url": "http://private.invalid", "token": "x" * 40}
    }

    class Opener:
        def open(self, request, timeout):
            assert timeout == 2
            assert request.get_header("X-cards-service") == "accounts"
            return io.BytesIO(payload)

    def build(*handlers):
        assert handlers[0].proxies == {}
        assert (
            handlers[1].redirect_request(
                None, None, 302, None, None, "http://foreign.invalid"
            )
            is None
        )
        return Opener()

    monkeypatch.setattr("cards_accounts.game_client.urllib.request.build_opener", build)
    with app.app_context():
        with pytest.raises(GameUnavailable):
            call_game("hearts", "preferences", {"user_id": 42})


def test_callback_timeout_is_retryable(app, monkeypatch):
    app.config["GAME_SERVICES"] = {
        "hearts": {"url": "http://private.invalid", "token": "x" * 40}
    }

    class Opener:
        def open(self, request, timeout):
            raise TimeoutError()

    monkeypatch.setattr(
        "cards_accounts.game_client.urllib.request.build_opener", lambda *args: Opener()
    )
    with app.app_context(), pytest.raises(GameUnavailable):
        call_game("hearts", "delete-user", {"user_id": 42})


@pytest.mark.parametrize(
    "exc",
    [
        http.client.IncompleteRead(b'{"version":'),
        http.client.BadStatusLine(""),
        http.client.RemoteDisconnected("closed"),
    ],
    ids=["incomplete-read", "bad-status-line", "remote-disconnected"],
)
def test_game_callback_catches_http_exception_without_retrying_delete(
    app, monkeypatch, exc
):
    app.config["GAME_SERVICES"] = {
        "hearts": {"url": "http://private.invalid", "token": "x" * 40}
    }
    attempts = 0

    class Opener:
        def open(self, request, timeout):
            nonlocal attempts
            attempts += 1
            raise exc

    monkeypatch.setattr(
        "cards_accounts.game_client.urllib.request.build_opener", lambda *args: Opener()
    )
    with app.app_context(), pytest.raises(GameUnavailable):
        call_game("hearts", "delete-user", {"user_id": 42, "request_id": "abc"})
    assert attempts == 1


def test_preferences_retries_once_on_transient_http_exception(app, monkeypatch):
    app.config["GAME_SERVICES"] = {
        "hearts": {"url": "http://private.invalid", "token": "x" * 40}
    }
    attempts = 0
    payload = json.dumps(
        {
            "version": 1,
            "preferences": {
                "card_style": "flourish",
                "hard_level": "harder",
                "mobile_layout": "single",
            },
        }
    ).encode()

    class Opener:
        def open(self, request, timeout):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise http.client.IncompleteRead(b"{")
            return io.BytesIO(payload)

    monkeypatch.setattr(
        "cards_accounts.game_client.urllib.request.build_opener", lambda *args: Opener()
    )
    with app.app_context():
        result = call_game("hearts", "preferences", {"user_id": 42})
    assert attempts == 2
    assert result["preferences"]["card_style"] == "flourish"


def test_preferences_http_exception_returns_unavailable_not_500(
    client, app, user, monkeypatch
):
    from cards_accounts import game_client

    app.config["GAME_SERVICES"] = {
        "hearts": {"url": "http://private.invalid", "token": "x" * 40}
    }
    attempts = 0

    class Opener:
        def open(self, request, timeout):
            nonlocal attempts
            attempts += 1
            raise http.client.BadStatusLine("")

    monkeypatch.setattr(
        "cards_accounts.game_client.call_game", game_client.call_game.__wrapped__
        if hasattr(game_client.call_game, "__wrapped__")
        else call_game,
    )
    monkeypatch.setattr(
        "cards_accounts.game_client.urllib.request.build_opener", lambda *args: Opener()
    )
    signed = sign_in(client)
    assert signed.status_code == 200
    assert signed.json["user"]["preferences"] is None
    assert signed.json["user"]["preferences_available"] is False
    assert attempts == 2


def test_deletion_http_exception_returns_202_pending_and_releases_lease(
    client, app, user, monkeypatch
):
    app.config["GAME_SERVICES"] = {
        "hearts": {"url": "http://hearts.invalid", "token": "x" * 40},
        "euchre": {"url": "http://euchre.invalid", "token": "y" * 40},
    }

    class Opener:
        def open(self, request, timeout):
            if "/euchre/" in request.full_url:
                raise http.client.IncompleteRead(b"")
            body = json.loads(request.data.decode())
            return io.BytesIO(
                json.dumps(
                    {
                        "version": 1,
                        "deleted": True,
                        "request_id": body["request_id"],
                    }
                ).encode()
            )

    monkeypatch.setattr("cards_accounts.deletions.call_game", call_game)
    monkeypatch.setattr(
        "cards_accounts.game_client.urllib.request.build_opener", lambda *args: Opener()
    )
    sign_in(client)
    res = post(client, "delete", {"password": PASSWORD})
    assert res.status_code == 202
    assert res.json["code"] == "DELETION_PENDING"
    with app.app_context():
        job = DeletionRequest.query.one()
        assert job.lease_owner is None
        assert job.lease_until is None
        assert json.loads(job.acknowledgements) == {"hearts": True}


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError(),
        urllib.error.HTTPError("http://private.invalid", 502, "Bad Gateway", {}, None),
    ],
    ids=["timeout", "http-error"],
)
def test_preferences_does_not_retry_timeout_or_http_error(app, monkeypatch, exc):
    app.config["GAME_SERVICES"] = {
        "hearts": {"url": "http://private.invalid", "token": "x" * 40}
    }
    attempts = 0

    class Opener:
        def open(self, request, timeout):
            nonlocal attempts
            attempts += 1
            raise exc

    monkeypatch.setattr(
        "cards_accounts.game_client.urllib.request.build_opener", lambda *args: Opener()
    )
    with app.app_context(), pytest.raises(GameUnavailable):
        call_game("hearts", "preferences", {"user_id": 42})
    assert attempts == 1
