"""Explicit migration job; runtime containers only check readiness."""

from pathlib import Path
import sys
from weakref import WeakKeyDictionary

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

from cards_accounts.extensions import db

REVISION = "accounts_005"

_EXPECTED_OPTIONAL_COLUMNS = {
    "account_card_backs": frozenset({"user_id", "game", "design", "display_mode"}),
    "account_turn_sound_options": frozenset(
        {"user_id", "game", "enabled", "sound", "volume"}
    ),
}
_TABLE_COLUMNS_CACHE: WeakKeyDictionary = WeakKeyDictionary()


def clear_schema_cache(engine=None):
    if engine is None:
        _TABLE_COLUMNS_CACHE.clear()
    else:
        _TABLE_COLUMNS_CACHE.pop(engine, None)


def table_columns(table_name):
    """Return column names for an optional table, caching only complete schemas per engine."""
    engine = db.engine
    cached = _TABLE_COLUMNS_CACHE.get(engine)
    if cached and table_name in cached:
        return cached[table_name]
    inspector = inspect(db.session.connection())
    if not inspector.has_table(table_name):
        return None
    columns = frozenset(column["name"] for column in inspector.get_columns(table_name))
    expected = _EXPECTED_OPTIONAL_COLUMNS.get(table_name, frozenset())
    if expected <= columns:
        _TABLE_COLUMNS_CACHE.setdefault(engine, {})[table_name] = columns
    return columns


def has_optional_table(table_name):
    engine = db.engine
    cached = _TABLE_COLUMNS_CACHE.get(engine)
    if cached and table_name in cached:
        return True
    return table_columns(table_name) is not None


def schema_ready():
    try:
        inspector = inspect(db.engine)
        required = {
            "users",
            "account_sessions",
            "password_reset_tokens",
            "account_deletion_requests",
            "account_id_sequence",
            "cards_accounts_alembic_version",
        }
        if not required <= set(inspector.get_table_names()):
            return False
        revision = db.session.execute(
            text("SELECT version_num FROM cards_accounts_alembic_version")
        ).scalar()
        # A compatible server is promoted before the additive migration. Keep
        # it ready on both revisions so migration and rollback remain possible.
        if revision == "accounts_001":
            return True
        if "account_turn_sound_options" not in inspector.get_table_names():
            return False
        if revision == "accounts_002":
            return True
        columns = {
            column["name"]
            for column in inspector.get_columns("account_turn_sound_options")
        }
        if not {"sound", "volume"} <= columns:
            return False
        if revision == "accounts_003":
            return True
        if not inspector.has_table("account_card_backs"):
            return False
        if revision == "accounts_004":
            return True
        return revision == REVISION and "display_mode" in {
            column["name"] for column in inspector.get_columns("account_card_backs")
        }
    except SQLAlchemyError:
        db.session.rollback()
        return False


def upgrade_schema():
    configuration = Config()
    configuration.set_main_option(
        "script_location", str(Path(__file__).resolve().parent.parent / "migrations")
    )
    with db.engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(61349201001)"))
        configuration.attributes["connection"] = connection
        command.upgrade(configuration, "head")
    clear_schema_cache(db.engine)


if __name__ == "__main__":
    from cards_accounts import create_app

    app = create_app()
    with app.app_context():
        if sys.argv[1:] == ["upgrade"]:
            upgrade_schema()
        elif sys.argv[1:] == ["retry-deletions"]:
            from cards_accounts.deletions import retry_pending

            print("Completed cleanup jobs:", retry_pending())
        elif sys.argv[1:] == ["check"]:
            raise SystemExit(0 if schema_ready() else 1)
        else:
            raise SystemExit("Use upgrade, check, or retry-deletions")
