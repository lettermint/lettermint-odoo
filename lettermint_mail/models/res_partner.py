from odoo import _, fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    lettermint_event_count = fields.Integer(
        compute="_compute_lettermint_event_count", groups="base.group_system"
    )

    def _compute_lettermint_event_count(self):
        Event = self.env["lettermint.event"].sudo()
        for partner in self:
            partner.lettermint_event_count = (
                Event.search_count([("recipient", "=", partner.email_normalized)])
                if partner.email_normalized
                else 0
            )

    def action_lettermint_events(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Lettermint events"),
            "res_model": "lettermint.event",
            "view_mode": "list,form",
            "domain": [("recipient", "=", self.email_normalized)],
        }
