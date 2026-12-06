"""Shared fixtures.

DB-backed tests use a separate database (`entitydelta_test`, created automatically on the
local Postgres (./scripts/dev-db.sh)) so real data is never touched. They are skipped if Postgres is down.
Override with TEST_DATABASE_URL.
"""

from __future__ import annotations

import asyncio
import os

import psycopg
import pytest

from db.connection import SCHEMA_PATH, open_pool

TEST_DSN = os.environ.get("TEST_DATABASE_URL", "postgresql://entity:entity@localhost:5434/entitydelta_test")
_TABLES = "change_events, entity_state, mobile_apps, web_scans, company_identifiers, companies"


def _admin_dsn(dsn: str) -> str:
    return dsn.rsplit("/", 1)[0] + "/postgres"


@pytest.fixture(scope="session")
def db_dsn() -> str:
    dbname = TEST_DSN.rsplit("/", 1)[1]
    try:
        with psycopg.connect(_admin_dsn(TEST_DSN), autocommit=True, connect_timeout=3) as c:
            if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone():
                c.execute(f'CREATE DATABASE "{dbname}"')
    except psycopg.OperationalError as e:
        pytest.skip(f"Postgres not reachable ({e.__class__.__name__}); run `./scripts/dev-db.sh start`")
    with psycopg.connect(TEST_DSN, autocommit=True) as c:
        c.execute(SCHEMA_PATH.read_text())
    return TEST_DSN


@pytest.fixture
def db(db_dsn, monkeypatch) -> str:
    """Empty test database; DATABASE_URL points at it for code that reads the env."""
    with psycopg.connect(db_dsn, autocommit=True) as c:
        c.execute(f"TRUNCATE {_TABLES} RESTART IDENTITY CASCADE")
    monkeypatch.setenv("DATABASE_URL", db_dsn)
    return db_dsn


@pytest.fixture
def run_db(db):
    """run_db(async_fn) -> runs async_fn(pool) against the clean test database."""

    def runner(fn):
        async def main():
            async with open_pool(db, max_size=4) as pool:
                return await fn(pool)

        return asyncio.run(main())

    return runner
