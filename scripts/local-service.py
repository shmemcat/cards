"""Development launcher for isolated split data; never reads project .env files."""

import sys

role, settings_path, operation = sys.argv[1:]
if role not in {"accounts", "hearts", "euchre", "golf", "handandfoot", "blackjack", "score"} or operation not in {
    "migrate",
    "serve",
}:
    raise SystemExit("Use accounts/hearts/euchre/golf/handandfoot/blackjack/score and migrate/serve")

import json
import os
from pathlib import Path
import re

root = Path(__file__).resolve().parent.parent
settings_file = Path(settings_path).resolve()
local_root = (root / ".local").resolve()
directory = settings_file.parent
if (
    directory.parent != local_root
    or not directory.name.startswith("split-")
    or settings_file.name != "settings.json"
):
    raise RuntimeError(
        "Split data must be in a dedicated Cards/.local/split-* directory"
    )
settings = json.loads(settings_file.read_text(encoding="utf-8"))
if settings.get("version") != 1:
    raise RuntimeError("Unsupported local stack settings")
database = (directory / (role + ".sqlite" if role in {"golf", "handandfoot", "blackjack", "score"} else "state.sqlite")).resolve()
if database.parent != directory:
    raise RuntimeError("Refusing a database outside the isolated stack directory")
paths = {
    "accounts": root / "api",
    "hearts": root.parent / "hearts/game-api",
    "euchre": root.parent / "euchre/api",
    "golf": root.parent / "golf/api",
    "handandfoot": root.parent / "handandfoot/api",
    "blackjack": root.parent / "blackjack/api",
    "score": root.parent / "score/api",
}
sys.path.insert(0, str(paths[role]))
origin = f"http://localhost:{settings['ports']['gateway']}"
games = ("hearts", "euchre", "golf") if os.environ.get("CARDS_DEV_GOLF") == "1" else ("hearts", "euchre")
if os.environ.get("CARDS_DEV_HANDANDFOOT") == "1":
    games += ("handandfoot",)
if os.environ.get("CARDS_DEV_BLACKJACK") == "1":
    games += ("blackjack",)
if os.environ.get("CARDS_DEV_SCORE") == "1":
    games += ("score",)
config = {
    "SQLALCHEMY_DATABASE_URI": "sqlite:///" + database.as_posix(),
    "CARDS_PUBLIC_URL": origin,
    "FRONTEND_URL": origin,
    "CORS_ORIGINS": [
        origin,
        "http://localhost:3001",
        "http://localhost:3002",
        "http://localhost:3003",
        "http://127.0.0.1:3003",
        *json.loads(os.environ.get("CARDS_DEV_WEB_ORIGINS", "[]")),
    ],
    "COMPONENT_VERSION": "local-split",
    "SOURCE_REVISION": "working-tree",
    # Cookies ignore ports: independent localhost stacks must not share them.
    # All games in this stack still use the same Cards account cookie.
    "CARDS_COOKIE_NAME": f"cards_session_{settings['ports']['gateway']}",
}
if role == "accounts":
    from cards_accounts import create_app
    from cards_accounts.extensions import db
    from cards_accounts.schema import upgrade_schema

    app = create_app(
        {
            **config,
            "JWT_SECRET": settings["jwt"],
            "CARDS_EMAIL_TRANSPORT": "file",
            "CARDS_EMAIL_OUTBOX": str(directory / "outbox"),
            "SMTP2GO_API_KEY": "",
            "INTERNAL_CLIENTS": {
                game
                + "-game": {
                    "token": settings["read"][game],
                    "scopes": ["sessions.validate", "profiles.read"],
                }
                for game in games
            },
            "GAME_SERVICES": {
                game: {
                    "url": f"http://127.0.0.1:{settings['ports'][game]}",
                    "token": settings["callbacks"][game],
                }
                for game in games
            },
            "START_DELETION_WORKER": operation == "serve",
        }
    )
else:
    import importlib

    package = role + "_server"
    create_app = importlib.import_module(package).create_app
    db = importlib.import_module(package + (".models" if role in {"handandfoot", "blackjack", "score"} else ".extensions")).db
    upgrade_schema = db.create_all if role == "handandfoot" else importlib.import_module(package + ".schema").upgrade_schema
    if role == "blackjack":
        os.environ["CARDS_ACCOUNTS_URL"] = f"http://127.0.0.1:{settings['ports']['accounts']}"
        os.environ["CARDS_SERVICE_ID"] = "blackjack-game"
        os.environ["CARDS_SERVICE_TOKEN"] = settings["read"]["blackjack"]
        os.environ["CORS_ORIGINS"] = ",".join(config["CORS_ORIGINS"])
        app, _ = create_app(
            {
                **config,
                "CARDS_GAME_ACCOUNT_TOKENS": {"blackjack": settings["callbacks"]["blackjack"]},
                "SECRET_KEY": settings["blackjackSecret"],
                "BLACKJACK_START_WORKER": operation == "serve",
                "BLACKJACK_AUTO_CREATE_SCHEMA": False,
                "BLACKJACK_VERSION": config["COMPONENT_VERSION"],
                "BLACKJACK_REVISION": config["SOURCE_REVISION"],
                "SESSION_COOKIE_NAME": f"blackjack_session_{settings['ports']['blackjack']}",
                "BLACKJACK_SECURE_COOKIE": False,
            }
        )
    else:
        app = create_app(
            {
                **config,
                "CARDS_ACCOUNTS_URL": f"http://127.0.0.1:{settings['ports']['accounts']}",
                "CARDS_SERVICE_ID": role + "-game",
                "CARDS_SERVICE_TOKEN": settings["read"][role],
                "GAME_ACCOUNT_TOKENS": {role: settings["callbacks"][role]},
                **({"SECRET_KEY": settings["golfSecret"], "START_GOLF_WORKER": operation == "serve"} if role == "golf" else {}),
                **({"SECRET_KEY": settings["handandfootSecret"], "START_WORKER": operation == "serve",
                    # Full-match rehearsals may shorten bot pauses; rules and deals stay unchanged.
                    "BOT_INTERVAL": settings.get("handandfootBotInterval", .65),
                    "SESSION_COOKIE_NAME": f"handandfoot_session_{settings['ports']['handandfoot']}",
                    "DEVELOPMENT_FIXTURES": True, "CARDS_COOKIE_SECURE": False,
                    "ALLOWED_ORIGINS": config["CORS_ORIGINS"]} if role == "handandfoot" else {}),
                **({"SCORE_PUBLIC_URL": "http://localhost:3006", "AUTO_CREATE_SCHEMA": False, "REQUIRE_ACCOUNTS": True} if role == "score" else {}),
            }
        )

if operation == "migrate":
    with app.app_context():
        upgrade_schema()
else:
    if role != "accounts":
        from sqlalchemy import event

        forbidden = (
            "users|account_sessions|password_reset_tokens|account_deletion_requests|account_turn_sound_options|account_card_backs"
        )
        forbidden += (
            "|euchre_tables|euchre_game_results"
            if role == "hearts"
            else "|active_games|user_stats|user_preferences|difficulty_stats|game_results"
        )
        with app.app_context():

            @event.listens_for(db.engine, "before_cursor_execute")
            def own_tables_only(
                connection, cursor, statement, parameters, context, executemany
            ):
                if re.search(
                    r'\b(?:FROM|JOIN|UPDATE|INTO)\s+["`]?\b(' + forbidden + r")\b",
                    statement,
                    re.I,
                ):
                    raise AssertionError(
                        "Game runtime attempted to access another service's records"
                    )

        provider = app.extensions["accounts"]
        original = provider._call

        def outside_gate(*args, **kwargs):
            if role in {"handandfoot", "score"}:
                assert not app.extensions["room_lock"]._is_owned()
            elif role == "blackjack":
                assert not app.extensions["blackjack_runtime"].lock._is_owned()
            elif role != "golf":
                assert not app.extensions["game_account_gate"]._is_owned()
            else:
                assert not app.extensions["golf_runtime"].lock._is_owned()
            return original(*args, **kwargs)

        provider._call = outside_gate
        socketio = (
            app.extensions["blackjack_socketio"]
            if role == "blackjack"
            else app.extensions["socketio"]
        )
        socketio.run(
            app,
            host="127.0.0.1",
            port=settings["ports"][role],
            use_reloader=False,
            log_output=False,
            allow_unsafe_werkzeug=True,
        )
    else:
        app.run(
            host="127.0.0.1",
            port=settings["ports"][role],
            threaded=True,
            use_reloader=False,
            load_dotenv=False,
        )
