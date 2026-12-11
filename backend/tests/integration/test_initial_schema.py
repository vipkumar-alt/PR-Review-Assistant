"""Run against an explicitly selected, migrated test database only."""

from __future__ import annotations

import os
import uuid

import psycopg
import pytest


def test_database_rejects_invalid_review_status() -> None:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")

    with psycopg.connect(database_url) as connection:
        database_name = connection.execute("SELECT current_database()").fetchone()
        if not database_name or not database_name[0].endswith("_test"):
            pytest.fail("integration tests require a database whose name ends with _test")
        with pytest.raises(psycopg.errors.CheckViolation):
            connection.execute(
                "INSERT INTO reviews (id, pr_url, status) VALUES (%s, %s, %s)",
                (uuid.uuid4(), "https://github.com/example/project/pull/1", "invalid"),
            )
        connection.rollback()
