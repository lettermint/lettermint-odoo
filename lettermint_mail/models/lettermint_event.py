import logging
from datetime import timedelta
from email.message import EmailMessage

import psycopg2

from markupsafe import escape as html_escape

from odoo import _, api, fields, models, modules, tools

from .lettermint_connection import parse_api_datetime

_logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BATCH_SIZE = 200
# Odoo processes an event one minute after it arrives. The send transaction of the email is then
# committed, so that Odoo does not replace the result of the event.
PROCESS_DELAY = timedelta(minutes=1)
# Minutes to wait before the next attempt, after the first, second, third, and fourth failure.
RETRY_DELAYS = [1, 5, 30, 120]


class LettermintEvent(models.Model):
    _name = "lettermint.event"
    _description = "Lettermint event"
    _order = "id desc"
    _rec_name = "event_type"

    connection_id = fields.Many2one(
        "lettermint.connection", required=True, ondelete="cascade", index=True, readonly=True
    )
    event_uid = fields.Char("Event ID", required=True, readonly=True)
    event_type = fields.Char("Event", required=True, index=True, readonly=True)
    occurred_at = fields.Datetime("Occurred", readonly=True)
    message_ref = fields.Char("Lettermint message ID", index=True, readonly=True)
    rfc_message_id = fields.Char("Odoo Message-ID", index=True, readonly=True)
    recipient = fields.Char(index=True, readonly=True)
    summary = fields.Char(readonly=True)
    sandbox = fields.Boolean(readonly=True)
    payload = fields.Json(readonly=True)
    state = fields.Selection(
        [
            ("pending", "Pending"),
            ("done", "Processed"),
            ("ignored", "Ignored"),
            ("failed", "Failed"),
        ],
        default="pending",
        required=True,
        index=True,
        readonly=True,
    )
    attempts = fields.Integer(readonly=True)
    next_attempt_at = fields.Datetime(readonly=True)
    error = fields.Text(readonly=True)

    if hasattr(models, "Constraint"):
        _unique_event = models.Constraint(
            "UNIQUE(connection_id, event_uid)", "Each Lettermint event is stored once."
        )
    else:
        _sql_constraints = [
            (
                "unique_event",
                "UNIQUE(connection_id, event_uid)",
                "Each Lettermint event is stored once.",
            )
        ]

    # ------------------------------------------------------------------
    # Storage
    # ------------------------------------------------------------------

    @api.model
    def _values_from_envelope(self, connection, envelope):
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        recipient = data.get("recipient")
        if envelope["event"].startswith("suppression.") and data.get("type") == "email":
            recipient = data.get("value")
        message_ref = data.get("message_id")
        rfc_message_id = metadata.get("odoo_message_id")
        return {
            "connection_id": connection.id,
            "event_uid": envelope["id"],
            "event_type": envelope["event"],
            "occurred_at": parse_api_datetime(envelope.get("timestamp")) or fields.Datetime.now(),
            "message_ref": message_ref if isinstance(message_ref, str) else False,
            "rfc_message_id": rfc_message_id if isinstance(rfc_message_id, str) else False,
            "recipient": tools.email_normalize(recipient) if isinstance(recipient, str) else False,
            "summary": self._summary(envelope["event"], data),
            "sandbox": envelope.get("sandbox") is True,
            "payload": dict(
                self._payload_to_store(envelope["event"], data),
                _context=envelope.get("context")
                if isinstance(envelope.get("context"), dict)
                else {},
            ),
        }

    @api.model
    def _payload_to_store(self, event_type, data):
        """Return the event data to keep. Modules can remove large or sensitive values."""
        return data

    @api.model
    def _summary(self, event_type, data):
        response = data.get("response") if isinstance(data.get("response"), dict) else {}
        parts = [
            response.get("enhanced_status_code") or response.get("status_code"),
            data.get("reason"),
            response.get("content"),
        ]
        text = " ".join(str(part) for part in parts if part)
        return text[:500] or False

    @api.model
    def _store(self, connection, envelope):
        """Store a verified event once. Return the event, or an empty recordset for a repeat."""
        values = self._values_from_envelope(connection, envelope)
        if self.sudo().search_count(
            [("connection_id", "=", connection.id), ("event_uid", "=", values["event_uid"])]
        ):
            return self.browse()
        try:
            with self.env.cr.savepoint():
                event = self.sudo().create(values)
        except psycopg2.IntegrityError:
            # Two deliveries of the same event arrived at the same time.
            return self.browse()
        if event.event_type == "webhook.test":
            event.state = "done"
        else:
            event.next_attempt_at = fields.Datetime.now() + PROCESS_DELAY
            self.env.ref("lettermint_mail.ir_cron_lettermint_events").sudo()._trigger(
                event.next_attempt_at
            )
        return event

    # ------------------------------------------------------------------
    # Processing
    # ------------------------------------------------------------------

    def _database_uuid(self):
        return self.env["ir.config_parameter"].sudo().get_param("database.uuid")

    def _is_from_this_database(self):
        """Return True when an outbound message event belongs to an email sent by this database."""
        self.ensure_one()
        metadata = (self.payload or {}).get("metadata") or {}
        return isinstance(metadata, dict) and metadata.get("odoo_db") == self._database_uuid()

    def _process(self):
        """Process one event. Return the new state: done or ignored."""
        self.ensure_one()
        handler = getattr(self, "_handle_" + self.event_type.replace(".", "_"), None)
        if handler is None:
            return "ignored"
        return handler() or "done"

    # ------------------------------------------------------------------
    # Delivery results
    # ------------------------------------------------------------------

    def _odoo_message(self):
        """Return the mail.message of the email, if Odoo still has it."""
        self.ensure_one()
        if not self.rfc_message_id:
            return self.env["mail.message"]
        return (
            self.env["mail.message"]
            .sudo()
            .search([("message_id", "=", self.rfc_message_id)], order="id", limit=1)
        )

    def _event_recipients(self):
        """Return the recipients of the event: its recipient, or the recipients of the API call."""
        self.ensure_one()
        if self.recipient:
            return {self.recipient}
        metadata = (self.payload or {}).get("metadata") or {}
        recipients = metadata.get("odoo_recipients") if isinstance(metadata, dict) else None
        if not isinstance(recipients, str):
            return set()
        return set(tools.email_normalize_all(recipients))

    def _matching_notifications(self, all_recipients=False):
        """Return the email notifications of the event recipients.

        With all_recipients, an event without a recipient applies to the recipients of the API
        call, or to all recipients of the message when Odoo did not send them as metadata.
        """
        notifications = self._odoo_message().notification_ids.filtered(
            lambda notification: notification.notification_type == "email"
        )
        recipients = self._event_recipients()
        if not recipients:
            return (
                notifications if all_recipients and not self.recipient else notifications.browse()
            )
        has_address = "mail_email_address" in notifications._fields

        def matches(notification):
            # Odoo sends to every address of a partner.
            addresses = set(tools.email_normalize_all(notification.res_partner_id.email or ""))
            if has_address and notification.mail_email_address:
                addresses |= set(tools.email_normalize_all(notification.mail_email_address))
            return bool(addresses & recipients)

        return notifications.filtered(matches)

    def _failure_type(self, model, preferred):
        """Return the preferred failure type when this Odoo version has it."""
        field = self.env[model]._fields["failure_type"]
        return preferred if preferred in field.get_values(self.env) else "unknown"

    def _failure_reason(self, text):
        details = f" ({self.summary})" if self.summary else ""
        return _("Lettermint: %(text)s%(details)s", text=text, details=details)

    def _apply_failure(self, failure_type, reason, all_recipients=False):
        """Mark the email as not delivered. A bounce or another failure is not replaced."""
        notifications = self._matching_notifications(all_recipients).filtered(
            lambda notification: (
                notification.notification_status in ("ready", "process", "pending", "sent")
            )
        )
        if not notifications:
            return
        notifications.write(
            {
                "notification_status": "exception",
                "failure_type": self._failure_type("mail.notification", failure_type),
                "failure_reason": reason,
            }
        )
        notifications.mail_message_id._notify_message_notification_update()

    def _apply_bounce(self):
        """Process a hard bounce like Odoo processes a bounce email."""
        if not self.recipient:
            return
        message_dict = {
            "bounced_email": self.recipient,
            "bounced_partner": self.env["res.partner"]
            .sudo()
            .search([("email_normalized", "=", self.recipient)]),
            "bounced_msg_ids": [self.rfc_message_id] if self.rfc_message_id else [],
            "bounced_message": self._odoo_message(),
            # Odoo converts the body from HTML to text. Escape it to keep addresses like <a@b.c>.
            "body": html_escape(self._failure_reason(_("the recipient server rejected the email"))),
            "email_from": "Lettermint",
            "to": self.recipient,
            "message_id": f"<lettermint-event-{self.event_uid}>",
        }
        self.env["mail.thread"].sudo()._routing_handle_bounce(EmailMessage(), message_dict)

    def _handle_message_hard_bounced(self):
        if not self._is_from_this_database():
            return "ignored"
        self._apply_bounce()
        return "done"

    def _handle_message_failed(self):
        if not self._is_from_this_database():
            return "ignored"
        self._apply_failure("unknown", self._failure_reason(_("delivery failed")))
        return "done"

    def _handle_message_suppressed(self):
        if not self._is_from_this_database():
            return "ignored"
        self._apply_failure(
            "mail_bl",
            self._failure_reason(_("the recipient is on the suppression list")),
        )
        return "done"

    def _handle_message_policy_rejected(self):
        if not self._is_from_this_database():
            return "ignored"
        # This event is about the email, not about one recipient.
        self._apply_failure(
            "mail_spam",
            self._failure_reason(_("the email was rejected by the content policy")),
            all_recipients=True,
        )
        return "done"

    # ------------------------------------------------------------------
    # Suppressions
    # ------------------------------------------------------------------

    def _handle_suppression_added(self):
        if not self.connection_id.sync_suppressions:
            return "ignored"
        payload = self.payload or {}
        found = self.env["lettermint.suppression"]._from_lettermint(
            self.connection_id, payload, context=payload.get("_context")
        )
        return "done" if found else "ignored"

    def _handle_suppression_removed(self):
        if not self.connection_id.sync_suppressions:
            return "ignored"
        found = self.env["lettermint.suppression"]._removed_in_lettermint(
            self.connection_id, self.payload or {}
        )
        return "done" if found else "ignored"

    def _handle_message_delivered(self):
        # Odoo already shows an accepted email as delivered. Keep the event for reference.
        return "done" if self._is_from_this_database() else "ignored"

    _handle_message_soft_bounced = _handle_message_delivered
    _handle_message_opened = _handle_message_delivered
    _handle_message_clicked = _handle_message_delivered
    _handle_message_spam_complaint = _handle_message_delivered
    _handle_message_unsubscribed = _handle_message_delivered

    def _commit(self):
        if not modules.module.current_test:
            self.env.cr.commit()

    @api.model
    def _cron_process_events(self, limit=BATCH_SIZE):
        now = fields.Datetime.now()
        event_ids = (
            self.sudo()
            .search(
                [
                    ("state", "=", "pending"),
                    "|",
                    ("next_attempt_at", "=", False),
                    ("next_attempt_at", "<=", now),
                ],
                order="id",
                limit=limit,
            )
            .ids
        )
        for event_id in event_ids:
            # Read one event at a time. An inbound event can hold a large message.
            event = self.sudo().browse(event_id)
            try:
                with self.env.cr.savepoint():
                    state = event._process()
                event.write({"state": state, "error": False})
            except Exception as error:  # keep processing the next events
                _logger.exception("Lettermint event %s could not be processed", event.id)
                attempts = event.attempts + 1
                event.write(
                    {
                        "attempts": attempts,
                        "state": "failed" if attempts >= MAX_ATTEMPTS else "pending",
                        "next_attempt_at": now
                        + timedelta(minutes=RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]),
                        "error": str(error)[:2000],
                    }
                )
            self._commit()
            event.invalidate_recordset(["payload"])
        if len(event_ids) == limit:
            self.env.ref("lettermint_mail.ir_cron_lettermint_events")._trigger()

    @api.model
    def _cron_cleanup(self):
        now = fields.Datetime.now()
        self.sudo().search(
            [
                ("state", "in", ("done", "ignored")),
                ("create_date", "<", now - timedelta(days=30)),
            ]
        ).unlink()
        self.sudo().search(
            [("state", "=", "failed"), ("create_date", "<", now - timedelta(days=90))]
        ).unlink()

    def action_retry(self):
        self.filtered(lambda event: event.state == "failed").write(
            {"state": "pending", "attempts": 0, "next_attempt_at": False, "error": False}
        )
        self.env.ref("lettermint_mail.ir_cron_lettermint_events")._trigger()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Lettermint"),
                "message": _("Odoo processes the events again in the background."),
                "type": "info",
            },
        }
