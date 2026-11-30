from odoo import _, fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    lettermint_connection_count = fields.Integer(compute="_compute_lettermint_connection_count")

    def _compute_lettermint_connection_count(self):
        count = self.env["lettermint.connection"].sudo().search_count([])
        for settings in self:
            settings.lettermint_connection_count = count

    def action_lettermint_setup(self):
        return {
            "type": "ir.actions.act_window",
            "name": _("Set up Lettermint"),
            "res_model": "lettermint.setup",
            "view_mode": "form",
            "target": "new",
        }

    def action_lettermint_connections(self):
        return self.env["ir.actions.act_window"]._for_xml_id(
            "lettermint_mail.action_lettermint_connection"
        )
