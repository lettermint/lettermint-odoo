from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from .common import PROJECT

DATABASE = "test-database-uuid"


@tagged("post_install", "-at_install")
class TestDeliveryResults(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param("database.uuid", DATABASE)
        cls.connection = cls.env["lettermint.connection"].create(
            {"name": "Shop", "project_ref": PROJECT, "webhook_secret": "whsec_test"}
        )
        cls.customer = cls.env["res.partner"].create(
            {"name": "Customer", "email": "Customer <customer@example.com>"}
        )
        cls.colleague = cls.env["res.partner"].create(
            {"name": "Colleague", "email": "colleague@example.com"}
        )
        cls.record = cls.env["res.partner"].create({"name": "Document"})

    def post(self):
        message = self.record.message_post(
            body="Hello",
            partner_ids=(self.customer | self.colleague).ids,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
        )
        message.notification_ids.write({"notification_status": "sent"})
        return message

    def notification(self, message, partner):
        return message.notification_ids.filtered(lambda n: n.res_partner_id == partner)

    def event(
        self, event_type, message, recipient="customer@example.com", database=DATABASE, **data
    ):
        envelope = {
            "id": f"{event_type}-{message.id}-{recipient}-{len(self.env['lettermint.event'].search([]))}",
            "event": event_type,
            "timestamp": "2026-11-30T12:00:00Z",
            "data": dict(
                {
                    "message_id": "lm-message",
                    "recipient": recipient,
                    "metadata": {"odoo_db": database, "odoo_message_id": message.message_id},
                    "response": {
                        "status_code": 550,
                        "enhanced_status_code": "5.1.1",
                        "content": "No such user",
                    },
                },
                **data,
            ),
        }
        with patch.object(type(self.env["ir.cron"]), "_trigger"):
            event = self.env["lettermint.event"]._store(self.connection, envelope)
            event.next_attempt_at = False
            self.env["lettermint.event"]._cron_process_events()
        return event

    def test_hard_bounce_uses_odoo_bounce_handling(self):
        message = self.post()
        event = self.event("message.hard_bounced", message)
        self.assertEqual(event.state, "done")
        customer = self.notification(message, self.customer)
        self.assertEqual(customer.notification_status, "bounce")
        self.assertEqual(customer.failure_type, "mail_bounce")
        self.assertIn("5.1.1", customer.failure_reason)
        self.assertEqual(self.customer.message_bounce, 1)
        self.assertEqual(self.notification(message, self.colleague).notification_status, "sent")

    def test_other_database_is_ignored(self):
        message = self.post()
        event = self.event("message.hard_bounced", message, database="other-database")
        self.assertEqual(event.state, "ignored")
        self.assertEqual(self.notification(message, self.customer).notification_status, "sent")
        self.assertEqual(self.customer.message_bounce, 0)

    def test_failed_and_suppressed(self):
        message = self.post()
        self.event("message.failed", message, reason="TLS required", response={"status_code": 550})
        customer = self.notification(message, self.customer)
        self.assertEqual(customer.notification_status, "exception")
        self.assertEqual(customer.failure_type, "unknown")
        self.assertIn("TLS required", customer.failure_reason)

        self.event(
            "message.suppressed", message, recipient="colleague@example.com", reason="hard_bounce"
        )
        colleague = self.notification(message, self.colleague)
        self.assertEqual(colleague.notification_status, "exception")
        expected = (
            "mail_bl"
            if "mail_bl" in colleague._fields["failure_type"].get_values(self.env)
            else "unknown"
        )
        self.assertEqual(colleague.failure_type, expected)

    def test_policy_rejection_applies_to_all_recipients(self):
        message = self.post()
        self.event("message.policy_rejected", message, recipient=None, reason="Spam score")
        self.assertEqual(set(message.notification_ids.mapped("notification_status")), {"exception"})

    def test_policy_rejection_applies_to_the_rejected_call(self):
        message = self.post()
        self.event(
            "message.policy_rejected",
            message,
            recipient=None,
            reason="Spam score",
            metadata={
                "odoo_db": DATABASE,
                "odoo_message_id": message.message_id,
                "odoo_recipients": "Customer@Example.com",
            },
        )
        self.assertEqual(self.notification(message, self.customer).notification_status, "exception")
        self.assertEqual(self.notification(message, self.colleague).notification_status, "sent")

    def test_partner_with_several_addresses(self):
        self.colleague.email = "colleague@example.com, second@example.com"
        message = self.post()
        self.event("message.failed", message, recipient="second@example.com")
        self.assertEqual(
            self.notification(message, self.colleague).notification_status, "exception"
        )

    def test_notification_without_partner(self):
        message = self.post()
        Notification = self.env["mail.notification"]
        if "mail_email_address" not in Notification._fields:
            self.skipTest("Odoo 18 notifications always have a partner.")
        notification = Notification.create(
            {
                "mail_message_id": message.id,
                "notification_type": "email",
                "mail_email_address": "Guest <guest@example.com>",
                "notification_status": "sent",
            }
        )
        self.event("message.failed", message, recipient="guest@example.com")
        self.assertEqual(notification.notification_status, "exception")

    def test_bounce_reason_keeps_addresses(self):
        message = self.post()
        self.event(
            "message.hard_bounced",
            message,
            response={
                "status_code": 550,
                "content": "<customer@example.com>: Recipient address rejected",
            },
        )
        self.assertIn(
            "<customer@example.com>: Recipient",
            self.notification(message, self.customer).failure_reason,
        )

    def test_statuses_do_not_move_backwards(self):
        message = self.post()
        self.event("message.hard_bounced", message)
        self.event("message.failed", message)
        self.event("message.delivered", message)
        self.assertEqual(self.notification(message, self.customer).notification_status, "bounce")

    def test_information_events_change_nothing(self):
        message = self.post()
        for event_type in (
            "message.delivered",
            "message.soft_bounced",
            "message.opened",
            "message.clicked",
            "message.spam_complaint",
            "message.unsubscribed",
        ):
            with self.subTest(event_type=event_type):
                self.assertEqual(self.event(event_type, message).state, "done")
        self.assertEqual(set(message.notification_ids.mapped("notification_status")), {"sent"})

    def test_unknown_message_is_harmless(self):
        message = self.env["mail.message"].new({"message_id": "<unknown@example.com>"})
        event = self.event("message.hard_bounced", message)
        self.assertEqual(event.state, "done")
        self.assertEqual(self.customer.message_bounce, 1)

    def test_partner_event_button(self):
        message = self.post()
        self.event("message.delivered", message)
        self.assertEqual(self.customer.lettermint_event_count, 1)
        action = self.customer.action_lettermint_events()
        self.assertEqual(action["domain"], [("recipient", "=", "customer@example.com")])
