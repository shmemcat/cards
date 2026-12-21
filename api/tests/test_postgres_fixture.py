"""Verify PostgreSQL rehearsal grants stay aligned with postgres-fixture checks."""

import importlib.util
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_PATH = ROOT / "scripts" / "postgres-fixture.py"
GRANTS_PATH = ROOT / "deploy" / "split" / "grants.sql"

spec = importlib.util.spec_from_file_location("postgres_fixture", FIXTURE_PATH)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)

TABLES_WITH_SERIAL_ID = {
    "users",
    "password_reset_tokens",
    "account_id_sequence",
    "active_games",
    "user_stats",
    "user_preferences",
    "difficulty_stats",
    "game_results",
    "euchre_game_results",
}

TABLES_WITH_NON_SERIAL_ID = {
    "account_deletion_requests",
}

ALL_TABLE_COLUMNS = {
    "users": ["id", "username"],
    "account_sessions": ["token_hash", "user_id"],
    "password_reset_tokens": ["id", "user_id"],
    "account_deletion_requests": ["id", "user_id"],
    "account_id_sequence": ["id", "next_id"],
    "account_turn_sound_options": ["user_id", "game"],
    "account_card_backs": ["user_id", "game"],
    "cards_accounts_alembic_version": ["version_num"],
    "active_games": ["id", "user_id"],
    "user_stats": ["id", "user_id"],
    "user_preferences": ["id", "user_id"],
    "difficulty_stats": ["id", "user_id"],
    "game_results": ["id", "user_id"],
    "hearts_account_deletions": ["user_id", "request_id"],
    "hearts_alembic_version": ["version_num"],
    "hearts_account_schema_version": ["version"],
    "euchre_tables": ["code", "snapshot"],
    "euchre_game_results": ["id", "user_id"],
    "euchre_account_deletions": ["user_id", "request_id"],
    "euchre_achievement_state": ["user_id", "unlocks"],
    "euchre_saved_games": ["game_id", "user_id"],
    "euchre_alembic_version": ["version_num"],
    "euchre_account_schema_version": ["version"],
}


def _parse_grants_sql():
    sql = GRANTS_PATH.read_text(encoding="utf-8")
    crud = {}
    for tables_raw, role in re.findall(
        r"GRANT\s+SELECT,\s*INSERT,\s*UPDATE,\s*DELETE\s+ON\s+([a-z0-9_,\s]+?)\s+TO\s+([a-z_]+);",
        sql,
    ):
        crud.setdefault(role, set()).update(
            name.strip() for name in tables_raw.split(",") if name.strip()
        )
    version = {}
    for tables_raw, role in re.findall(
        r"GRANT\s+SELECT\s+ON\s+([a-z0-9_,\s]+?)\s+TO\s+([a-z_]+);",
        sql,
    ):
        version.setdefault(role, set()).update(
            name.strip() for name in tables_raw.split(",") if name.strip()
        )
    sequences = set(
        re.findall(r"\('([a-z_]+)',\s*'([a-z0-9_]+)'\)", sql)
    )
    return crud, version, sequences


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value

    def scalar(self):
        return self._value

    def one(self):
        return self._value


class _FakeInspector:
    def __init__(self, present_tables, expected_schema):
        self._present_tables = list(present_tables)
        self._expected_schema = expected_schema
        self.inspected_columns = []

    def get_table_names(self, schema=None):
        assert schema == self._expected_schema
        return list(self._present_tables)

    def get_columns(self, table, schema=None):
        assert schema == self._expected_schema
        if table not in self._present_tables:
            raise AssertionError(f"get_columns called on absent table {table}")
        self.inspected_columns.append(table)
        return [{"name": name} for name in ALL_TABLE_COLUMNS[table]]


class _FakeConnection:
    def __init__(
        self,
        present_tables,
        *,
        schema="public",
        table_priv_overrides=None,
        seq_priv_overrides=None,
    ):
        self.schema = schema
        self.present_tables = set(present_tables)
        self.table_priv_overrides = table_priv_overrides or {}
        self.seq_priv_overrides = seq_priv_overrides or {}
        self.serial_sequence_queries = []

    def execute(self, statement, params=None):
        sql = str(statement)
        params = params or {}
        if sql == "SELECT current_schema()":
            return _ScalarResult(self.schema)
        if "pg_get_serial_sequence" in sql:
            qualified = params["table"]
            schema_name, table = qualified.split(".", 1)
            assert schema_name == self.schema
            if table not in self.present_tables:
                raise RuntimeError(f'relation "{qualified}" does not exist')
            if "id" not in ALL_TABLE_COLUMNS[table]:
                raise RuntimeError(
                    f'column "id" of relation "{table}" does not exist'
                )
            self.serial_sequence_queries.append(table)
            if table in TABLES_WITH_SERIAL_ID:
                return _ScalarResult(f"{self.schema}.{table}_id_seq")
            assert table in TABLES_WITH_NON_SERIAL_ID
            return _ScalarResult(None)
        if "FROM pg_roles" in sql:
            return _ScalarResult((False, False, False, False))
        if "has_schema_privilege" in sql:
            return _ScalarResult(False)
        if "pg_has_role" in sql:
            return _ScalarResult(False)
        if "has_table_privilege" in sql:
            role = params["role"]
            _, table = params["table"].split(".", 1)
            privilege = params["privilege"]
            key = (role, table, privilege)
            if key in self.table_priv_overrides:
                return _ScalarResult(self.table_priv_overrides[key])
            allowed = (
                table in fixture.OWNED_TABLES[role]
                and privilege in {"SELECT", "INSERT", "UPDATE", "DELETE"}
            ) or (table in fixture.VERSION_TABLES[role] and privilege == "SELECT")
            return _ScalarResult(allowed)
        if "has_sequence_privilege" in sql:
            role = params["role"]
            sequence = params["sequence"]
            privilege = params["privilege"]
            key = (role, sequence, privilege)
            if key in self.seq_priv_overrides:
                return _ScalarResult(self.seq_priv_overrides[key])
            table = sequence.split(".", 1)[1].removesuffix("_id_seq")
            allowed = table in fixture.OWNED_TABLES[role] and privilege != "UPDATE"
            return _ScalarResult(allowed)
        raise AssertionError(f"Unexpected SQL: {sql}")


def test_grants_sql_matches_postgres_fixture_maps():
    crud_grants, version_grants, sequence_grants = _parse_grants_sql()
    assert crud_grants == fixture.OWNED_TABLES
    assert version_grants == fixture.VERSION_TABLES
    assert "euchre_saved_games" in fixture.OWNED_TABLES["euchre_runtime"]

    # Every owned and version table belongs to exactly one runtime role.
    seen = set()
    for table_map in (fixture.OWNED_TABLES, fixture.VERSION_TABLES):
        for tables in table_map.values():
            assert not (seen & tables)
            seen |= tables

    # Sequence grants cover every serial-id table under its owning role.
    expected_sequences = {
        (role, table)
        for role, tables in fixture.OWNED_TABLES.items()
        for table in tables
        if table in TABLES_WITH_SERIAL_ID
    }
    assert sequence_grants == expected_sequences


def test_verify_privileges_current_schema_including_euchre_saved_games(monkeypatch):
    present = list(ALL_TABLE_COLUMNS.keys())
    conn = _FakeConnection(present, schema="hearts")
    inspector = _FakeInspector(present, "hearts")
    monkeypatch.setattr(fixture, "inspect", lambda _conn: inspector)

    result = fixture.verify_privileges(conn)

    assert result["roles"] == 3
    expected_checks = 3 * (len(present) * 7 + len(TABLES_WITH_SERIAL_ID) * 3)
    assert result["permissionChecks"] == expected_checks
    assert set(conn.serial_sequence_queries) == (
        TABLES_WITH_SERIAL_ID | TABLES_WITH_NON_SERIAL_ID
    )
    assert "euchre_saved_games" not in conn.serial_sequence_queries


def test_verify_privileges_skips_absent_optional_tables_on_older_images(monkeypatch):
    absent = {
        "euchre_saved_games",
        "euchre_achievement_state",
        "account_card_backs",
    }
    present = [table for table in ALL_TABLE_COLUMNS if table not in absent]
    conn = _FakeConnection(present, schema="public")
    inspector = _FakeInspector(present, "public")
    monkeypatch.setattr(fixture, "inspect", lambda _conn: inspector)

    result = fixture.verify_privileges(conn)

    assert result["roles"] == 3
    expected_checks = 3 * (len(present) * 7 + len(TABLES_WITH_SERIAL_ID) * 3)
    assert result["permissionChecks"] == expected_checks
    assert not (set(inspector.inspected_columns) & absent)
    assert not (set(conn.serial_sequence_queries) & absent)


def test_verify_privileges_rejects_missing_or_extra_euchre_saved_games_grant(
    monkeypatch,
):
    present = list(ALL_TABLE_COLUMNS.keys())
    inspector = _FakeInspector(present, "public")
    monkeypatch.setattr(fixture, "inspect", lambda _conn: inspector)

    missing_grant = _FakeConnection(
        present,
        table_priv_overrides={("euchre_runtime", "euchre_saved_games", "SELECT"): False},
    )
    with pytest.raises(AssertionError):
        fixture.verify_privileges(missing_grant)

    cross_role_grant = _FakeConnection(
        present,
        table_priv_overrides={("hearts_runtime", "euchre_saved_games", "SELECT"): True},
    )
    with pytest.raises(AssertionError):
        fixture.verify_privileges(cross_role_grant)
