import logging

from .team_api import TeamApiError, TeamClient

_logger = logging.getLogger(__name__)


def _delete_webhooks(env):
    """Delete the webhooks of the connections in Lettermint, if Lettermint can be reached."""
    base_url = env["ir.config_parameter"].sudo().get_param("lettermint.api_url")
    connections = (
        env["lettermint.connection"]
        .sudo()
        .with_context(active_test=False)
        .search([("webhook_ref", "!=", False)])
    )
    for connection in connections:
        try:
            TeamClient(connection.team_token or "", base_url).delete(
                f"/webhooks/{connection.webhook_ref}"
            )
        except TeamApiError as error:
            _logger.warning(
                "Could not delete Lettermint webhook %s during uninstall: %s",
                connection.webhook_ref,
                error,
            )


def uninstall_hook(env):
    _delete_webhooks(env)
    # Keep server records and their business links. Disable API servers before
    # Odoo removes the custom fields and resets the authentication selection.
    env.cr.execute(
        "UPDATE ir_mail_server SET active = false, smtp_host = NULL, smtp_pass = NULL WHERE smtp_authentication = 'lettermint'"
    )
    env["ir.mail_server"].invalidate_model()
    env["ir.config_parameter"].sudo().search([("key", "=like", "lettermint.%")]).unlink()
