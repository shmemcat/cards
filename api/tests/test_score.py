import io
import json
import urllib.error

from cards_accounts.deletions import DeletionRequest, process_deletion
from cards_accounts.extensions import db
from cards_accounts.game_client import GameUnavailable, call_game
from cards_accounts.models import User
from tests.conftest import PASSWORD, post, sign_in


def test_configured_score_cleanup_is_required_before_final_deletion(
    client, app, user, monkeypatch
):
    app.config["GAME_SERVICES"]["score"] = {
        "url": "http://127.0.0.1:5106",
        "token": "callback-" * 5,
    }
    sign_in(client)
    calls = []
    blocked = {"score"}

    def cleanup(game, operation, data):
        calls.append((game, operation, data["user_id"], data["request_id"]))
        if game in blocked:
            raise GameUnavailable("test score outage")
        return {"version": 1, "deleted": True, "request_id": data["request_id"]}

    monkeypatch.setattr("cards_accounts.deletions.call_game", cleanup)
    response = post(client, "delete", {"password": PASSWORD})
    assert response.status_code == 202
    with app.app_context():
        job = DeletionRequest.query.one()
        job_id = job.id
        assert db.session.get(User, user) is not None
        assert json.loads(job.acknowledgements) == {"hearts": True, "euchre": True}
        blocked.clear()
        assert process_deletion(job_id)
        job = db.session.get(DeletionRequest, job_id)
        assert job.status == "completed"
        assert json.loads(job.acknowledgements) == {
            "hearts": True,
            "euchre": True,
            "score": True,
        }
        assert db.session.get(User, user) is None
    assert calls == [
        ("hearts", "delete-user", user, job_id),
        ("euchre", "delete-user", user, job_id),
        ("score", "delete-user", user, job_id),
        ("score", "delete-user", user, job_id),
    ]


def test_score_503_keeps_deletion_pending_and_retries_through_http_client(
    client, app, user, monkeypatch
):
    score_token = "score-callback-" + "s" * 30
    app.config["GAME_SERVICES"] = {
        "hearts": {"url": "http://127.0.0.1:5101", "token": "h" * 40},
        "euchre": {"url": "http://127.0.0.1:5102", "token": "e" * 40},
        "score": {"url": "http://127.0.0.1:5106", "token": score_token},
    }
    requests_seen = []
    score_unavailable = True

    class Opener:
        def open(self, request, timeout):
            body = json.loads(request.data.decode("utf-8"))
            requests_seen.append(
                (
                    request.full_url,
                    request.get_header("X-cards-service"),
                    request.get_header("Authorization"),
                    body,
                )
            )
            if request.full_url.endswith("/_internal/games/v1/score/delete-user"):
                if score_unavailable:
                    raise urllib.error.HTTPError(
                        request.full_url,
                        503,
                        "Service Unavailable",
                        {},
                        io.BytesIO(b'{"error":"Database temporarily unavailable"}'),
                    )
            return io.BytesIO(
                json.dumps(
                    {
                        "version": 1,
                        "deleted": True,
                        "request_id": body["request_id"],
                    }
                ).encode("utf-8")
            )

    monkeypatch.setattr("cards_accounts.deletions.call_game", call_game)
    monkeypatch.setattr(
        "cards_accounts.game_client.urllib.request.build_opener",
        lambda *args: Opener(),
    )
    sign_in(client)
    response = post(client, "delete", {"password": PASSWORD})
    assert response.status_code == 202
    assert response.json["code"] == "DELETION_PENDING"
    with app.app_context():
        job = DeletionRequest.query.one()
        job_id = job.id
        assert db.session.get(User, user) is not None
        assert job.status == "pending"
        assert json.loads(job.acknowledgements) == {"hearts": True, "euchre": True}
        score_unavailable = False
        assert process_deletion(job_id)
        job = db.session.get(DeletionRequest, job_id)
        assert job.status == "completed"
        assert json.loads(job.acknowledgements) == {
            "hearts": True,
            "euchre": True,
            "score": True,
        }
        assert db.session.get(User, user) is None

    score_calls = [
        entry
        for entry in requests_seen
        if entry[0] == "http://127.0.0.1:5106/_internal/games/v1/score/delete-user"
    ]
    assert len(score_calls) == 2
    for url, service, auth, body in score_calls:
        assert service == "accounts"
        assert auth == "Bearer " + score_token
        assert body == {"user_id": user, "request_id": job_id}


def test_unconfigured_score_is_not_called_during_deletion(
    client, app, user, monkeypatch
):
    assert "score" not in app.config["GAME_SERVICES"]
    sign_in(client)
    calls = []

    def cleanup(game, operation, data):
        calls.append(game)
        return {"version": 1, "deleted": True, "request_id": data["request_id"]}

    monkeypatch.setattr("cards_accounts.deletions.call_game", cleanup)
    response = post(client, "delete", {"password": PASSWORD})
    assert response.status_code == 200
    assert calls == ["hearts", "euchre"]
