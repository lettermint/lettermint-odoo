from odoo import api, models


class Setup(models.TransientModel):
    _inherit = "lettermint.setup"

    @api.model
    def _token_models(self):
        return super()._token_models() + ["lettermint.inbound.setup"]
