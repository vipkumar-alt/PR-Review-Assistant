"""Explicit initialization of application and LangGraph database tables."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from pydantic import ValidationError

from app.config import get_settings


def initialize_database(database_url: str, checkpoint_url: str) -> None:
    """Run application migrations, then initialize LangGraph-owned tables."""

    backend_dir = Path(__file__).resolve().parent.parent
    config = Config(str(backend_dir / "alembic.ini"))
    config.attributes["database_url"] = database_url
    command.upgrade(config, "head")
    asyncio.run(initialize_checkpoints(checkpoint_url))


async def initialize_checkpoints(checkpoint_url: str) -> None:
    """Use the checkpointer's supported setup API and managed connection."""

    async with AsyncPostgresSaver.from_conn_string(checkpoint_url) as checkpointer:
        await checkpointer.setup()


def main() -> int:
    """Initialize explicitly, without exposing provider errors."""

    parser = argparse.ArgumentParser(prog="python -m app.cli")
    parser.add_argument("command", choices=("init-db",))
    parser.parse_args()
    try:
        settings = get_settings()
        initialize_database(settings.database_url, settings.checkpoint_database_url)
    except ValidationError:
        print("Invalid or missing configuration; check your environment settings.", file=sys.stderr)
        return 1
    except Exception:
        print(
            "Database initialization failed; check connectivity and permissions.", file=sys.stderr
        )
        return 1
    print("Application migrations and checkpoint tables are initialized.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
