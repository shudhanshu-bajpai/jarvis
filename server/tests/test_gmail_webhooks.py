import base64
import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import ANY, Mock, patch

from fastapi import FastAPI, HTTPException, Request

from server.app.api.v1.webhooks import (
    PubSubEnvelope,
    decode_notification,
    receive_gmail_pubsub_event,
    verify_pubsub_identity,
)


class FakeResult:
    def __init__(self, inserted: bool) -> None:
        self.inserted = inserted

    def fetchone(self) -> tuple[str] | None:
        return ("message-123",) if self.inserted else None


class FakeConnection:
    def __init__(self, inserted: bool) -> None:
        self.inserted = inserted
        self.query = ""
        self.parameters: tuple[object, ...] = ()

    def execute(self, query: str, parameters: tuple[object, ...]) -> FakeResult:
        self.query = query
        self.parameters = parameters
        return FakeResult(self.inserted)


class FakePool:
    def __init__(self, inserted: bool = True) -> None:
        self.connection_instance = FakeConnection(inserted)

    @contextmanager
    def connection(self):
        yield self.connection_instance


class GmailWebhookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = FastAPI()
        self.app.state.db_pool = FakePool()
        self.request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/integrations/webhook/gmail-events",
                "headers": [],
                "app": self.app,
            }
        )

    def test_decodes_gmail_notification(self) -> None:
        notification = {"emailAddress": "user@example.com", "historyId": "123456"}
        encoded = base64.b64encode(json.dumps(notification).encode()).decode()

        self.assertEqual(decode_notification(encoded), notification)

    def test_rejects_invalid_base64(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            decode_notification("not base64!")

        self.assertEqual(raised.exception.status_code, 400)

    @patch("server.app.api.v1.webhooks.run_gmail_sync")
    def test_stores_gmail_notification_and_acknowledges_message(self, sync: Mock) -> None:
        notification = {"emailAddress": "user@example.com", "historyId": "123456"}
        encoded = base64.b64encode(json.dumps(notification).encode()).decode()
        envelope = PubSubEnvelope.model_validate(
            {
                "message": {
                    "messageId": "message-123",
                    "data": encoded,
                    "publishTime": "2026-11-17T10:00:00Z",
                },
                "subscription": "projects/demo/subscriptions/gmail",
            }
        )

        response = receive_gmail_pubsub_event(envelope, self.request)

        self.assertEqual(
            response,
            {"received": True, "messageId": "message-123", "duplicate": False},
        )
        connection = self.app.state.db_pool.connection_instance
        self.assertIn("ON CONFLICT (message_id) DO NOTHING", connection.query)
        self.assertEqual(connection.parameters[1:4], (
            "projects/demo/subscriptions/gmail",
            "user@example.com",
            "123456",
        ))
        self.assertEqual(connection.parameters[4], datetime(2026, 11, 17, 10, tzinfo=timezone.utc))
        sync.assert_called_once_with(self.request, mailbox="user@example.com")

    @patch("server.app.api.v1.webhooks.run_gmail_sync")
    def test_retries_sync_when_a_stored_notification_is_redelivered(self, sync: Mock) -> None:
        self.app.state.db_pool = FakePool(inserted=False)
        data = base64.b64encode(b'{"emailAddress":"user@example.com","historyId":"123456"}').decode()
        envelope = PubSubEnvelope.model_validate({"message": {"messageId": "message-123", "data": data}})

        self.assertTrue(receive_gmail_pubsub_event(envelope, self.request)["duplicate"])
        sync.assert_called_once_with(self.request, mailbox="user@example.com")

    def test_acknowledges_duplicate_message(self) -> None:
        self.app.state.db_pool = FakePool(inserted=False)
        envelope = PubSubEnvelope.model_validate(
            {
                "message": {
                    "messageId": "message-123",
                    "data": base64.b64encode(b"test").decode(),
                }
            }
        )

        response = receive_gmail_pubsub_event(envelope, self.request)

        self.assertTrue(response["duplicate"])

    @patch(
        "server.app.api.v1.webhooks.verify_oauth2_token",
        return_value={"email": "pubsub@example.iam.gserviceaccount.com", "email_verified": True},
    )
    @patch(
        "server.app.api.v1.webhooks.get_gmail_pubsub_service_account",
        return_value="pubsub@example.iam.gserviceaccount.com",
    )
    @patch(
        "server.app.api.v1.webhooks.get_gmail_pubsub_audience",
        return_value="https://jarvis.example.com/integrations/webhook/gmail-events",
    )
    def test_verifies_pubsub_oidc_token(
        self,
        _audience: Mock,
        _service_account: Mock,
        verify_token: Mock,
    ) -> None:
        verify_pubsub_identity("Bearer signed-token")

        verify_token.assert_called_once_with(
            "signed-token",
            ANY,
            audience="https://jarvis.example.com/integrations/webhook/gmail-events",
        )

    @patch(
        "server.app.api.v1.webhooks.get_gmail_pubsub_service_account",
        return_value="pubsub@example.iam.gserviceaccount.com",
    )
    @patch("server.app.api.v1.webhooks.get_gmail_pubsub_audience", return_value="expected")
    @patch(
        "server.app.api.v1.webhooks.verify_oauth2_token",
        return_value={"email": "attacker@example.com", "email_verified": True},
    )
    def test_rejects_unexpected_pubsub_identity(
        self,
        _verify_token: Mock,
        _audience: Mock,
        _service_account: Mock,
    ) -> None:
        with self.assertRaises(HTTPException) as raised:
            verify_pubsub_identity("Bearer signed-token")

        self.assertEqual(raised.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
