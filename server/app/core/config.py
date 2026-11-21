import os
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(PROJECT_ROOT / ".env")
load_dotenv(PROJECT_ROOT / "server" / ".env")


def get_database_url() -> str:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("Set DATABASE_URL in the environment, .env, or server/.env.")
    return database_url


def get_gmail_pubsub_audience() -> str | None:
    return os.getenv("GMAIL_PUBSUB_AUDIENCE")


def get_gmail_pubsub_service_account() -> str | None:
    return os.getenv("GMAIL_PUBSUB_SERVICE_ACCOUNT")
