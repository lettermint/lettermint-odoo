from odoo import models


class Setup(models.TransientModel):
    _inherit = "lettermint.setup"

    def _compute_show_campaigns(self):
        self.show_campaigns = True


class Connection(models.Model):
    _inherit = "lettermint.connection"

    def _lettermint_after_setup(self, servers):
        """Use the campaign server for new campaigns."""
        result = super()._lettermint_after_setup(servers)
        if servers.get("broadcast"):
            parameters = self.env["ir.config_parameter"].sudo()
            parameters.set_param("mass_mailing.outgoing_mail_server", True)
            parameters.set_param("mass_mailing.mail_server_id", servers["broadcast"].id)
        return result

    def _lettermint_before_disconnect(self):
        """Stop using a campaign server of this connection as the default."""
        result = super()._lettermint_before_disconnect()
        parameters = self.env["ir.config_parameter"].sudo()
        default_server = parameters.get_param("mass_mailing.mail_server_id")
        if default_server and default_server.isdigit():
            if int(default_server) in self.mail_server_ids.ids:
                parameters.set_param("mass_mailing.mail_server_id", False)
                parameters.set_param("mass_mailing.outgoing_mail_server", False)
        return result


class Event(models.Model):
    _inherit = "lettermint.event"

    def _matching_traces(self, all_recipients=False):
        """Return the campaign trace of the email. Each campaign email has its own Message-ID."""
        self.ensure_one()
        if not self.rfc_message_id:
            return self.env["mailing.trace"]
        return self.env["mailing.trace"].sudo().search([("message_id", "=", self.rfc_message_id)])

    def _apply_failure(self, failure_type, reason, all_recipients=False):
        result = super()._apply_failure(failure_type, reason, all_recipients=all_recipients)
        traces = self._matching_traces(all_recipients).filtered(
            lambda trace: trace.trace_status in ("outgoing", "process", "pending", "sent")
        )
        if failure_type == "mail_bl":
            # Odoo cancels email to a blocked address in the same way.
            traces.write(
                {"trace_status": "cancel", "failure_type": "mail_bl", "failure_reason": reason}
            )
        else:
            traces.write(
                {
                    "trace_status": "error",
                    "failure_type": self._failure_type("mailing.trace", failure_type),
                    "failure_reason": reason,
                }
            )
        return result
