"""Refuse to run the backend test suite against the application database."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

from alembic import command
from alembic.config import Config


test_database_url = os.environ.get("SMARTPLANT_TEST_DATABASE_URL", "").strip()
if not test_database_url:
    raise RuntimeError(
        "Set SMARTPLANT_TEST_DATABASE_URL to a dedicated PostgreSQL database whose name includes 'test'. "
        "The backend test suite will not use DATABASE_URL."
    )
database_name = urlparse(test_database_url).path.strip("/").lower()
if "test" not in database_name:
    raise RuntimeError("SMARTPLANT_TEST_DATABASE_URL database name must include 'test'.")

# Override application configuration before any app/database imports happen in tests.
os.environ["DATABASE_URL"] = test_database_url
os.environ["APP_ENV"] = "test"
os.environ["ENABLE_LIVE_TICKER"] = "false"
os.environ["ENABLE_IN_PROCESS_INGEST_WORKER"] = "false"
os.environ["DOMO_DEVELOPER_TOKEN"] = ""
os.environ["DOMO_INSTANCE_URL"] = ""

backend_dir = Path(__file__).resolve().parents[1]
alembic_cfg = Config(str(backend_dir / "alembic.ini"))
command.upgrade(alembic_cfg, "head")
