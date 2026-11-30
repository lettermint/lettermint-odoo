import logging
from datetime import timedelta

import psycopg2

from odoo import _, api, fields, models, modules, tools

from .lettermint_connection import parse_api_datetime

_logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
BATCH_SIZE = 200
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
            "payload": self._payload_to_store(envelope["event"], data),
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
            self.env.ref("lettermint_mail.ir_cron_lettermint_events")._trigger()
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

    def _commit(self):
        if not modules.module.current_test:
            self.env.cr.commit()

    @api.model
    def _cron_process_events(self, limit=BATCH_SIZE):
        now = fields.Datetime.now()
        events = self.sudo().search(
            [
                ("state", "=", "pending"),
                "|",
                ("next_attempt_at", "=", False),
                ("next_attempt_at", "<=", now),
            ],
            order="id",
            limit=limit,
        )
        for event in events:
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
        if len(events) == limit:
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
