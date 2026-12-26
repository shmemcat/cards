import pytest

from cards_accounts.account_sessions import valid_origin
from cards_accounts.card_backs import CARD_BACK_DESIGNS
from cards_accounts.deletions import DeletionRequest, process_deletion
from cards_accounts.extensions import db
from cards_accounts.game_client import GameUnavailable
from cards_accounts.models import User
from tests.conftest import PASSWORD, post, private_headers, sign_in


def test_blackjack_origin_is_local_only(app):
    with app.test_request_context(headers={"Origin": "http://localhost:3005"}):
        assert valid_origin()
    with app.test_request_context(headers={"Origin": "http://127.0.0.1:3005"}):
        assert valid_origin()
    app.config["CARDS_PUBLIC_URL"] = "https://cards.shmem.dev"
    with app.test_request_context(headers={"Origin": "http://localhost:3005"}):
        assert not valid_origin()


def test_configured_blackjack_cleanup_is_required_before_final_deletion(
    client, app, user, monkeypatch
):
    app.config["GAME_SERVICES"]["blackjack"] = {
        "url": "http://127.0.0.1:5105",
        "token": "callback-" * 5,
    }
    sign_in(client)
    calls = []
    blocked = {"blackjack"}

    def cleanup(game, operation, data):
        calls.append(game)
        if game in blocked:
            raise GameUnavailable("test outage")
        return {"version": 1, "deleted": True, "request_id": data["request_id"]}

    monkeypatch.setattr("cards_accounts.deletions.call_game", cleanup)
    response = post(client, "delete", {"password": PASSWORD})
    assert response.status_code == 202
    with app.app_context():
        assert db.session.get(User, user) is not None
        blocked.clear()
        assert process_deletion(DeletionRequest.query.one().id)
        assert db.session.get(User, user) is None
    assert calls == ["hearts", "euchre", "blackjack", "blackjack"]


def test_blackjack_card_backs_defaults_and_all_38_designs(client, app, user):
    signed = sign_in(client).json["user"]
    assert signed["card_backs"]["blackjack"] == "midnight-espresso"
    assert signed["card_back_display"]["blackjack"] == "uniform"
    post(client, "profile", {"card_back": {"game": "golf", "design": "ginkgo"}})
    result = post(
        client, "profile", {"card_back": {"game": "blackjack", "display": "players"}}
    )
    assert result.status_code == 200
    assert result.json["user"]["card_backs"] == {
        "golf": "ginkgo",
        "handandfoot": "single-leaves",
        "blackjack": "midnight-espresso",
    }
    assert result.json["user"]["card_back_display"] == {
        "golf": "uniform",
        "handandfoot": "uniform",
        "blackjack": "players",
    }
    assert len(CARD_BACK_DESIGNS["blackjack"]) == 38
    for design in sorted(CARD_BACK_DESIGNS["blackjack"]):
        result = post(
            client, "profile", {"card_back": {"game": "blackjack", "design": design}}
        )
        assert result.status_code == 200
        assert result.json["user"]["card_backs"]["blackjack"] == design
        assert result.json["user"]["card_backs"]["golf"] == "ginkgo"
        assert result.json["user"]["card_back_display"]["blackjack"] == "players"
    second_device = app.test_client()
    assert sign_in(second_device).json["user"]["card_backs"]["blackjack"] == design
    profile = client.post(
        "/_internal/accounts/v1/profiles",
        json={"user_ids": [user]},
        headers=private_headers(),
    ).json["profiles"][0]
    assert profile["blackjack_card_back"] == design
    assert "card_back_display" not in profile


@pytest.mark.parametrize(
    "design", ["argyle", "single-leaves", "unknown", "../other.svg", None]
)
def test_unapproved_blackjack_backs_are_rejected_atomically(client, user, design):
    sign_in(client)
    result = post(
        client,
        "profile",
        {"card_back": {"game": "blackjack", "design": design, "display": "players"}},
    )
    assert result.status_code == 400
    saved = client.get("/account/session").json["user"]
    assert saved["card_backs"]["blackjack"] == "midnight-espresso"
    assert saved["card_back_display"]["blackjack"] == "uniform"


def test_blackjack_turn_sound_persists_independently(client, app, user):
    signed = sign_in(client).json["user"]
    assert signed["turn_sound"]["blackjack"] is False
    assert signed["turn_sound_options"]["blackjack"] == {"sound": "pop", "volume": 0.15}
    result = post(
        client,
        "profile",
        {
            "turn_sound": {
                "game": "blackjack",
                "enabled": True,
                "sound": "chime",
                "volume": 0.6,
            }
        },
    )
    assert result.status_code == 200
    saved = result.json["user"]
    assert saved["turn_sound"]["blackjack"] is True
    assert saved["turn_sound"]["golf"] is False
    assert saved["turn_sound_options"]["blackjack"] == {"sound": "chime", "volume": 0.6}
    second_device = app.test_client()
    restored = sign_in(second_device).json["user"]
    assert restored["turn_sound"]["blackjack"] is True
    assert restored["turn_sound_options"]["blackjack"] == {"sound": "chime", "volume": 0.6}
