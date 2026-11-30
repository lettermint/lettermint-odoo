from odoo import api, models

from .lettermint_suppression import SKIP_PUSH


class MailBlacklist(models.Model):
    _inherit = "mail.blacklist"

    def _lettermint_sync(self):
        return not self.env.context.get(SKIP_PUSH)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if self._lettermint_sync():
            self.env["lettermint.suppression"]._blocklist_added(
                records.filtered("active").mapped("email")
            )
        return records

    def write(self, vals):
        before = {record.id: (record.email, record.active) for record in self}
        result = super().write(vals)
        if ("active" in vals or "email" in vals) and self._lettermint_sync():
            removed = [
                email
                for record in self
                for email, active in [before[record.id]]
                if active and (not record.active or record.email != email)
            ]
            added = [
                record.email
                for record in self
                if record.active
                and (not before[record.id][1] or record.email != before[record.id][0])
            ]
            Suppression = self.env["lettermint.suppression"]
            Suppression._blocklist_removed(removed)
            Suppression._blocklist_added(added)
        return result

    def unlink(self):
        emails = self.filtered("active").mapped("email")
        result = super().unlink()
        if self._lettermint_sync():
            self.env["lettermint.suppression"]._blocklist_removed(emails)
        return result
