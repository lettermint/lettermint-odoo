import json
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import HttpCase, TransactionCase, tagged

from ..controllers.main import SignatureError, verify_signature
from .common import PROJECT, sign

SECRET = "whsec_test-secret"


def envelope(event="message.delivered", event_id="evt-1", **data):
    return {
        "id": event_id,
        "event": event,
        "timestamp": "2026-11-30T12:00:00.000Z",
        "sandbox": False,
        "data": dict(
            {
                "message_id": "lm-message-1",
                "recipient": "Reader@Example.com",
                "metadata": {"odoo_db": "db-uuid", "odoo_message_id": "<odoo@example.com>"},
                "response": {"status_code": 250, "enhanced_status_code": "2.0.0", "content": "OK"},
            },
            **data,
        ),
    }


@tagged("post_install", "-at_install")
class TestSignature(TransactionCase):
    def test_signature_rules(self):
        body = b'{"id":"evt","event":"webhook.test","data":{}}'
        now = 1_800_000_000
        headers = sign(SECRET, body, now)
        verify_signature(
            SECRET, body, headers["X-Lettermint-Signature"], headers["X-Lettermint-Delivery"], now
        )
        # Lettermint can send more than one v1 value. One match is enough.
        verify_signature(
            SECRET,
            body,
            f"t={now},v1=deadbeef," + headers["X-Lettermint-Signature"].split(",")[1],
            str(now),
            now,
        )
        cases = {
            "signature_header_missing": (None, str(now), now),
            "signature_header_malformed": ("t=abc,v1=00", str(now), now),
            "delivery_header_missing": (headers["X-Lettermint-Signature"], None, now),
            "delivery_timestamp_mismatch": (headers["X-Lettermint-Signature"], str(now + 1), now),
            "timestamp_out_of_tolerance": (headers["X-Lettermint-Signature"], str(now), now + 301),
            "signature_mismatch": (f"t={now},v1=" + "0" * 64, str(now), now),
        }
        for reason, (signature, delivery, at) in cases.items():
            with self.subTest(reason=reason), self.assertRaises(SignatureError) as error:
                verify_signature(SECRET, body, signature, delivery, at)
            self.assertEqual(str(error.exception), reason)
        # Unusual characters are refused, not an error.
        for signature, delivery in (("t=١٢٣,v1=00", "١٢٣"), (f"t={now},v1=é", str(now))):
            with self.assertRaises(SignatureError):
                verify_signature(SECRET, body, signature, delivery, now)
        with self.assertRaises(SignatureError):
            verify_signature(
                SECRET,
                body + b" ",
                headers["X-Lettermint-Signature"],
                headers["X-Lettermint-Delivery"],
                now,
            )


@tagged("post_install", "-at_install")
class TestWebhookEndpoint(HttpCase):
    def setUp(self):
        super().setUp()
        self.connection = (
            self.env["lettermint.connection"]
            .sudo()
            .create({"name": "Shop", "project_ref": PROJECT, "webhook_secret": SECRET})
        )
        self.url = "/lettermint/webhook/" + self.connection.webhook_key

    def post(self, payload, headers=None, url=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return self.url_open(url or self.url, data=body, headers=headers or sign(SECRET, body))

    def events(self):
        return (
            self.env["lettermint.event"].sudo().search([("connection_id", "=", self.connection.id)])
        )

    def test_event_is_stored_once(self):
        with patch.object(type(self.env["ir.cron"]), "_trigger") as trigger:
            first = self.post(envelope())
            second = self.post(envelope())
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        event = self.events()
        self.assertEqual(len(event), 1)
        self.assertEqual(event.event_type, "message.delivered")
        self.assertEqual(event.recipient, "reader@example.com")
        self.assertEqual(event.message_ref, "lm-message-1")
        self.assertEqual(event.rfc_message_id, "<odoo@example.com>")
        self.assertEqual(event.summary, "2.0.0 OK")
        self.assertEqual(event.state, "pending")
        self.assertEqual(event.occurred_at, fields.Datetime.to_datetime("2026-11-30 12:00:00"))
        trigger.assert_called()

    def test_test_event_is_done(self):
        response = self.post(
            {
                "id": "test-1",
                "event": "webhook.test",
                "timestamp": "2026-11-30T12:00:00Z",
                "data": {},
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.events().state, "done")
        self.assertTrue(self.connection.last_event_at)

    def test_rejected_requests(self):
        body = json.dumps(envelope()).encode()
        stale = sign(SECRET, body, int(time.time()) - 600)
        wrong = sign("whsec_other", body)
        self.assertEqual(self.post(body, stale).status_code, 401)
        self.assertEqual(self.post(body, wrong).status_code, 401)
        self.assertEqual(self.post(body, {"Content-Type": "application/json"}).status_code, 401)
        self.assertEqual(self.post(body, url="/lettermint/webhook/unknown").status_code, 404)
        self.assertEqual(self.post(b"not json").status_code, 400)
        self.assertEqual(self.post({"event": "message.delivered"}).status_code, 400)
        self.connection.active = False
        self.assertEqual(self.post(body).status_code, 404)
        self.assertFalse(self.events())


@tagged("post_install", "-at_install")
class TestEventProcessing(TransactionCase):
    def setUp(self):
        super().setUp()
        self.connection = self.env["lettermint.connection"].create(
            {"name": "Shop", "project_ref": PROJECT, "webhook_secret": SECRET}
        )
        self.Event = self.env["lettermint.event"]

    def store(self, **kwargs):
        with patch.object(type(self.env["ir.cron"]), "_trigger"):
            event = self.Event._store(self.connection, envelope(**kwargs))
        event.next_attempt_at = False
        return event

    def test_event_waits_for_the_send_transaction(self):
        with patch.object(type(self.env["ir.cron"]), "_trigger") as trigger:
            event = self.Event._store(self.connection, envelope(event="message.scheduled"))
        self.assertEqual(trigger.call_args.args[0], event.next_attempt_at)
        self.Event._cron_process_events()
        self.assertEqual(event.state, "pending")
        event.next_attempt_at = fields.Datetime.now() - timedelta(seconds=1)
        self.Event._cron_process_events()
        self.assertEqual(event.state, "ignored")

    def test_unknown_event_is_ignored(self):
        event = self.store(event="message.scheduled")
        self.Event._cron_process_events()
        self.assertEqual(event.state, "ignored")

    def test_failures_are_retried_then_failed(self):
        event = self.store()
        with patch.object(
            type(self.Event),
            "_handle_message_delivered",
            side_effect=ValueError("broken"),
            create=True,
        ):
            for _attempt in range(4):
                self.Event._cron_process_events()
                self.assertEqual(event.state, "pending")
                self.assertTrue(event.next_attempt_at)
                # The event waits before the next attempt.
                self.Event._cron_process_events()
                self.assertEqual(event.attempts, _attempt + 1)
                event.next_attempt_at = False
            self.Event._cron_process_events()
        self.assertEqual(event.state, "failed")
        self.assertEqual(event.attempts, 5)
        self.assertIn("broken", event.error)
        self.assertEqual(self.connection.failed_event_count, 1)
        with patch.object(type(self.env["ir.cron"]), "_trigger"):
            event.action_retry()
        self.assertEqual((event.state, event.attempts), ("pending", 0))
        self.assertFalse(event.next_attempt_at)

    def test_database_check(self):
        event = self.store()
        self.assertFalse(event._is_from_this_database())
        self.env["ir.config_parameter"].sudo().set_param("database.uuid", "db-uuid")
        self.assertTrue(event._is_from_this_database())

    def test_suppression_recipient(self):
        event = self.store(
            event="suppression.added",
            event_id="evt-2",
            type="email",
            value="Blocked@Example.com",
            reason="hard_bounce",
        )
        self.assertEqual(event.recipient, "blocked@example.com")

    def test_cleanup(self):
        done = self.store()
        failed = self.store(event_id="evt-3")
        recent = self.store(event_id="evt-4")
        done.state = "done"
        failed.state = "failed"
        self.env.cr.execute(
            "UPDATE lettermint_event SET create_date = %s WHERE id IN %s",
            [fields.Datetime.now() - timedelta(days=31), (done.id, failed.id)],
        )
        self.Event.invalidate_model()
        self.Event._cron_cleanup()
        self.assertFalse(done.exists())
        self.assertTrue(failed.exists())
        self.assertTrue(recent.exists())
