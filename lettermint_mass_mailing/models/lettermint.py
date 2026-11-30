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
