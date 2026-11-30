from odoo import models

from ..transport import MAIL_ID_HEADER


class MailMail(models.Model):
    _inherit = "mail.mail"

    def _prepare_outgoing_list(self, *args, **kwargs):
        # The parameters differ between Odoo 18 and 19. The server is the first one.
        outgoing = super()._prepare_outgoing_list(*args, **kwargs)
        server = kwargs.get("mail_server") or (args[0] if args else False) or self.mail_server_id
        if server and server.smtp_authentication == "lettermint":
            for values in outgoing:
                values["headers"] = dict(values["headers"], **{MAIL_ID_HEADER: str(self.id)})
        return outgoing
