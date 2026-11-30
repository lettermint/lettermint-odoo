import logging

from odoo import _, fields, models
from odoo.exceptions import AccessError, UserError

from ..team_api import TeamApiError, TeamClient

_logger = logging.getLogger(__name__)


class Disconnect(models.TransientModel):
    _name = "lettermint.disconnect"
    _description = "Disconnect Lettermint"

    connection_id = fields.Many2one("lettermint.connection", required=True, ondelete="cascade")
    # Like the setup wizard, Odoo never sends the token back to the browser.
    setup_token = fields.Char(
        "Team API token",
        compute="_compute_setup_token",
        inverse="_inverse_setup_token",
        help="Optional. With a team API token, Odoo also deletes the API tokens that it created.",
    )
    setup_token_value = fields.Char(groups="base.group_system", copy=False)

    def _compute_setup_token(self):
        self.setup_token = False

    def _inverse_setup_token(self):
        for wizard in self:
            if wizard.setup_token:
                wizard.setup_token_value = wizard.setup_token.strip()
        # Do not return the entered value in the response to the browser.
        self.invalidate_recordset(["setup_token"])

    def _delete(self, client, path, problems):
        try:
            client.delete(path)
        except TeamApiError as error:
            if error.status != 404:
                problems.append(str(error))

    def action_disconnect(self):
        self.ensure_one()
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only administrators can disconnect Lettermint."))
        connection = self.connection_id.sudo()
        setup_token = self.setup_token_value or ""
        base_url = self.env["ir.config_parameter"].sudo().get_param("lettermint.api_url")
        # Change Odoo first. When a template or campaign still uses a server, Odoo refuses to
        # archive it, and nothing changes in Lettermint.
        try:
            with self.env.cr.savepoint():
                connection._lettermint_before_disconnect()
                connection.mail_server_ids.write({"active": False, "lettermint_token": False})
        except UserError as error:
            # The rollback restores the database, but not the settings cache of this worker.
            self.env.registry.clear_cache()
            # Return the error instead of raising it, so that removing the token is kept.
            self.write({"setup_token_value": False})
            return self._notification(str(error), "danger")
        problems = []
        try:
            if connection.webhook_ref:
                client = TeamClient(setup_token or connection.team_token, base_url)
                self._delete(client, f"/webhooks/{connection.webhook_ref}", problems)
            if setup_token:
                client = TeamClient(setup_token, base_url)
                if connection.project_token_ref:
                    self._delete(
                        client,
                        f"/projects/{connection.project_ref}/api-tokens/"
                        f"{connection.project_token_ref}",
                        problems,
                    )
                for path in connection._lettermint_remote_paths():
                    self._delete(client, path, problems)
                if connection.team_token_ref:
                    self._delete(client, f"/team/api-tokens/{connection.team_token_ref}", problems)
        except TeamApiError as error:
            problems.append(str(error))
        name = connection.name
        remote = connection._remote_name()
        revoked = bool(setup_token)
        # Odoo keeps the token only while the wizard needs it. Removing the connection also
        # removes this wizard.
        self.write({"setup_token_value": False})
        connection.unlink()
        if problems:
            message = _(
                "Odoo removed the connection to %(name)s, but Lettermint reported a problem: "
                "%(problem)s Check the webhook and the API tokens named %(remote)s in Lettermint.",
                name=name,
                problem=problems[0],
                remote=remote,
            )
            kind = "warning"
        elif revoked:
            message = _(
                "Odoo removed the connection to %(name)s and deleted its API tokens in Lettermint.",
                name=name,
            )
            kind = "success"
        else:
            message = _(
                "Odoo removed the connection to %(name)s. Delete the API tokens named %(remote)s "
                "in Lettermint.",
                name=name,
                remote=remote,
            )
            kind = "info"
        return self._notification(message, kind)

    def _notification(self, message, kind):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Lettermint"),
                "message": message,
                "type": kind,
                "sticky": True,
                "next": {"type": "ir.actions.act_window_close"},
            },
        }
