import logging
from urllib.parse import urlsplit

from odoo import _, api, models

from odoo.addons.lettermint_mail.transport import LOCAL_HOSTS

from ..inbound import message_bytes

_logger = logging.getLogger(__name__)

# The parts of a message.inbound event that Odoo keeps after processing. The message is in Odoo.
KEPT_KEYS = ("route", "message_id", "recipient", "subject", "is_spam", "spam_score", "_context")
# Odoo raises this error when no record and no alias match an incoming email.
NO_ROUTE = "No possible route found"


class LettermintEvent(models.Model):
    _inherit = "lettermint.event"

    @api.model
    def _values_from_envelope(self, connection, envelope):
        values = super()._values_from_envelope(connection, envelope)
        if envelope["event"] != "message.inbound":
            return values
        payload = values["payload"]
        if not connection._is_own_inbound(payload, payload.get("_context")):
            # Email of another inbound route. Another application processes it, and Odoo does
            # not keep its content.
            values["payload"] = {key: payload[key] for key in KEPT_KEYS if key in payload}
        elif isinstance(payload.get("raw"), dict) and payload["raw"].get("url"):
            # Odoo downloads the original message. The parsed content is not necessary.
            values["payload"] = {
                key: value for key, value in payload.items() if key not in ("body", "attachments")
            }
        return values

    def _summary(self, event_type, data):
        if event_type == "message.inbound":
            sender = data.get("from") if isinstance(data.get("from"), dict) else {}
            text = _(
                "From %(sender)s: %(subject)s",
                sender=sender.get("email") or "-",
                subject=data.get("subject") or "",
            )
            return text[:500]
        if event_type == "inbound.rejected":
            smtp = data.get("smtp") if isinstance(data.get("smtp"), dict) else {}
            return (
                " ".join(
                    str(part)
                    for part in (data.get("reason"), smtp.get("code"), smtp.get("message"))
                    if part
                )[:500]
                or False
            )
        return super()._summary(event_type, data)

    def _handle_message_inbound(self):
        data = self.payload or {}
        if not self.connection_id._is_own_inbound(data, data.get("_context")):
            # Another inbound route of the project. Another application processes it.
            return "ignored"
        raw = message_bytes(data, allow_local=self._local_lettermint())
        state = "done"
        try:
            with self.env.cr.savepoint():
                self.env["mail.thread"].sudo().message_process(
                    False, raw, save_original=False, strip_attachments=False
                )
        except ValueError as error:
            if NO_ROUTE not in str(error):
                raise
            # Odoo found no record and no alias for the recipient. Odoo logs the reason.
            _logger.info("Lettermint inbound email %s was not routed: %s", self.message_ref, error)
            self.summary = _("Not delivered in Odoo: no record or alias matches the recipient.")
            state = "ignored"
        # Remove the message content and the signed download links from the event.
        self.payload = {key: data[key] for key in KEPT_KEYS if key in data}
        return state

    def _local_lettermint(self):
        """Return True when the system parameter lettermint.api_url points to a local instance.

        Only then can a download address be on a local host.
        """
        value = self.env["ir.config_parameter"].sudo().get_param("lettermint.api_url") or ""
        try:
            return (urlsplit(value.strip()).hostname or "") in LOCAL_HOSTS
        except ValueError:
            return False

    def _handle_inbound_rejected(self):
        # Lettermint refused the email in the SMTP conversation. Keep the event for reference.
        return "done"
