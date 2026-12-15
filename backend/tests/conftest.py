"""Refuse to run the backend test suite against the application database."""
from __future__ import annotations

import os
import pytest
from urllib.parse import urlparse

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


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
os.environ["AUTH_MODE"] = "demo"
os.environ["ALLOW_DEMO_AUTH"] = "true"
os.environ["PROCESS_ROLE"] = "web"
os.environ["ENABLE_LIVE_TICKER"] = "false"
os.environ["ENABLE_IN_PROCESS_INGEST_WORKER"] = "false"
os.environ["DOMO_DEVELOPER_TOKEN"] = ""
os.environ["DOMO_INSTANCE_URL"] = ""

worker_url = os.environ["SMARTPLANT_TEST_WORKER_DATABASE_URL"]
api_target, worker_target = map(urlparse, (test_database_url, worker_url))
if (api_target.hostname, api_target.port, api_target.path) != (worker_target.hostname, worker_target.port, worker_target.path):
    raise RuntimeError("Both role URLs must point at the same dedicated test database.")
if (api_target.username, worker_target.username) != ("smartplant_api", "smartplant_worker"):
    raise RuntimeError("Tests require the real API and worker logins.")


@pytest.fixture(scope="session")
def worker_sessions():
    engine = create_engine(worker_url)
    try:
        yield sessionmaker(engine, expire_on_commit=False, autoflush=False, info={"system_database_session": True})
    finally:
        engine.dispose()
