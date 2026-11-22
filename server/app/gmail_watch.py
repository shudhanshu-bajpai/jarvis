import os

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from psycopg.errors import LockNotAvailable
from requests import RequestException

from .core.config import get_database_url
from .gmail_integrations.pool import open_pool
from .gmail_sync import GMAIL_API, initialize_gmail_message_store, load_gmail_credentials, sync_gmail_messages


def main() -> None:
    topic = os.getenv("GMAIL_PUBSUB_TOPIC")
    if not topic:
        raise SystemExit("Set GMAIL_PUBSUB_TOPIC to projects/PROJECT_ID/topics/TOPIC_ID.")
    credentials = load_gmail_credentials()
    if credentials is None:
        raise SystemExit("Connect Gmail before setting up its watch.")

    try:
        with open_pool(get_database_url()) as pool, AuthorizedSession(credentials, refresh_timeout=15) as session:
            initialize_gmail_message_store(pool)
            sync_gmail_messages(pool, session, wait_for_lock=True)
            response = session.post(f"{GMAIL_API}/watch", json={"topicName": topic}, timeout=15)
            response.raise_for_status()
            sync_gmail_messages(pool, session)
    except LockNotAvailable:
        raise SystemExit("Timed out waiting for a Gmail sync to finish. Try again shortly.") from None
    except GoogleAuthError:
        raise SystemExit("Gmail authorization failed. Reconnect Gmail and try again.") from None
    except RequestException as error:
        status_code = error.response.status_code if error.response is not None else "unavailable"
        raise SystemExit(f"Gmail API request failed ({status_code}). Check the API and topic settings.") from None
    print("Gmail watch enabled. Renew it daily with this same command.")


if __name__ == "__main__":
    main()
