from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from odoo.addons.lettermint_mail.tests.common import PROJECT

DATABASE = "test-database-uuid"


@tagged("post_install", "-at_install")
class TestCampaignResults(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param("database.uuid", DATABASE)
        cls.connection = cls.env["lettermint.connection"].create(
            {"name": "Shop", "project_ref": PROJECT, "webhook_secret": "whsec_test"}
        )
        cls.mailing = cls.env["mailing.mailing"].create(
            {
                "subject": "Campaign",
                "email_from": "sender@example.com",
                "mailing_model_id": cls.env.ref("mass_mailing.model_mailing_list").id,
                "body_html": "<p>Campaign</p>",
            }
        )

    def trace(self, email):
        contact = self.env["mailing.contact"].create({"name": email, "email": email})
        return self.env["mailing.trace"].create(
            {
                "mass_mailing_id": self.mailing.id,
                "model": "mailing.contact",
                "res_id": contact.id,
                "email": email,
                "message_id": f"<campaign-{contact.id}@example.com>",
                "trace_status": "sent",
            }
        )

    def event(self, event_type, trace, **data):
        envelope = {
            "id": f"{event_type}-{trace.id}",
            "event": event_type,
            "timestamp": "2026-11-30T12:00:00Z",
            "data": dict(
                {
                    "message_id": "lm-message",
                    "recipient": trace.email,
                    "metadata": {"odoo_db": DATABASE, "odoo_message_id": trace.message_id},
                },
                **data,
            ),
        }
        with patch.object(type(self.env["ir.cron"]), "_trigger"):
            event = self.env["lettermint.event"]._store(self.connection, envelope)
            event.next_attempt_at = False
            self.env["lettermint.event"]._cron_process_events()
        return event

    def test_bounce_updates_trace_and_contact(self):
        trace = self.trace("bounce@example.com")
        self.event("message.hard_bounced", trace)
        self.assertEqual(trace.trace_status, "bounce")
        self.assertEqual(trace.failure_type, "mail_bounce")
        contact = self.env["mailing.contact"].browse(trace.res_id)
        self.assertEqual(contact.message_bounce, 1)

    def test_suppressed_and_failed(self):
        suppressed = self.trace("suppressed@example.com")
        failed = self.trace("failed@example.com")
        self.event("message.suppressed", suppressed, reason="unsubscribe")
        self.event("message.failed", failed, reason="TLS required")
        self.assertEqual((suppressed.trace_status, suppressed.failure_type), ("cancel", "mail_bl"))
        self.assertEqual((failed.trace_status, failed.failure_type), ("error", "unknown"))
        self.assertIn("TLS required", failed.failure_reason)

    def test_opened_trace_is_not_replaced(self):
        trace = self.trace("open@example.com")
        trace.set_opened()
        self.event("message.failed", trace)
        self.assertEqual(trace.trace_status, "open")
