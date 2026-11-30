import logging

from odoo import _, fields, models

from odoo.addons.lettermint_mail.team_api import TeamApiError

_logger = logging.getLogger(__name__)

INBOUND_EVENTS = ["message.inbound", "inbound.rejected"]
MX_HOST = "lettermint.mx"


class LettermintConnection(models.Model):
    _inherit = "lettermint.connection"

    inbound_route_ref = fields.Char("Inbound route ID", readonly=True, copy=False)
    inbound_route_slug = fields.Char("Inbound route", readonly=True, copy=False)
    inbound_domain = fields.Char("Incoming email domain", readonly=True, copy=False)
    inbound_verified = fields.Boolean("MX record verified", readonly=True, copy=False)
    inbound_mx_host = fields.Char("MX host", compute="_compute_inbound_mx_host")
    inbound_company_id = fields.Many2one("res.company", readonly=True, copy=False)
    inbound_alias_domain_id = fields.Many2one(
        "mail.alias.domain", ondelete="set null", readonly=True, copy=False
    )
    inbound_previous_alias_domain_id = fields.Many2one(
        "mail.alias.domain",
        "Previous alias domain",
        ondelete="set null",
        readonly=True,
        copy=False,
    )

    def _compute_inbound_mx_host(self):
        self.inbound_mx_host = MX_HOST

    def _sending_domains(self):
        """Return the domains in the FROM filters of the outgoing mail servers."""
        self.ensure_one()
        domains = []
        for server in self.sudo().mail_server_ids:
            for part in (server.from_filter or "").split(","):
                domain = part.strip().rpartition("@")[2].lower()
                if domain and domain not in domains:
                    domains.append(domain)
        return domains

    def _is_own_inbound(self, data, context):
        """Return True when an inbound event is for the inbound route of this connection."""
        self.ensure_one()
        if not self.inbound_route_ref:
            return False
        context = context if isinstance(context, dict) else {}
        if context.get("route_id"):
            return context["route_id"] == self.inbound_route_ref
        return bool(data.get("route")) and data["route"] == self.inbound_route_slug

    def _webhook_events(self):
        events = super()._webhook_events()
        if self.inbound_route_ref:
            events += INBOUND_EVENTS
        return events

    def _lettermint_remote_paths(self):
        paths = super()._lettermint_remote_paths()
        if self.inbound_route_ref:
            paths.append(f"/routes/{self.inbound_route_ref}")
        return paths

    def _restore_alias_domain(self):
        """Give the company and its aliases the alias domain from before the setup."""
        for connection in self.sudo().filtered("inbound_alias_domain_id"):
            company = connection.inbound_company_id
            previous = connection.inbound_previous_alias_domain_id
            if company and company.alias_domain_id == connection.inbound_alias_domain_id:
                company.alias_domain_id = previous
            if previous:
                self.env["mail.alias"].sudo().search(
                    [("alias_domain_id", "=", connection.inbound_alias_domain_id.id)]
                ).write({"alias_domain_id": previous.id})
            connection.inbound_alias_domain_id = False

    def _lettermint_before_disconnect(self):
        result = super()._lettermint_before_disconnect()
        # Without the connection, replies to the inbound domain no longer reach Odoo.
        self._restore_alias_domain()
        return result

    def _check_inbound(self, client):
        """Read the MX verification of the inbound route. Return report lines."""
        if not self.inbound_route_ref:
            return []
        route = client.data(f"/routes/{self.inbound_route_ref}")
        verified = bool(route.get("inbound_domain_verified_at"))
        self.inbound_verified = verified
        if verified:
            return [_("Incoming email for %(domain)s is ready.", domain=self.inbound_domain)]
        return [
            _(
                "The MX record of %(domain)s does not point to %(host)s yet. Lettermint checks it "
                "again regularly.",
                domain=self.inbound_domain,
                host=MX_HOST,
            )
        ]

    def action_check(self):
        result = super().action_check()
        for connection in self.filtered("inbound_route_ref"):
            try:
                lines = connection._check_inbound(connection._client())
            except TeamApiError as error:
                lines = [str(error)]
            connection.status_message = "\n".join(filter(None, [connection.status_message] + lines))
        return result

    def action_setup_inbound(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Set up incoming email"),
            "res_model": "lettermint.inbound.setup",
            "view_mode": "form",
            "target": "new",
            "context": {"default_connection_id": self.id},
        }

    def _uninstall_inbound(self):
        """Undo the inbound setup when the module is removed. The route stays in Lettermint."""
        for connection in (
            self.sudo().with_context(active_test=False).search([("inbound_route_ref", "!=", False)])
        ):
            connection._restore_alias_domain()
            if not connection.webhook_ref or not connection.team_token:
                continue
            events = [
                event for event in connection._webhook_events() if event not in INBOUND_EVENTS
            ]
            try:
                connection._client().put(f"/webhooks/{connection.webhook_ref}", {"events": events})
            except Exception as error:  # Lettermint cannot be reached. The uninstall continues.
                _logger.warning("Could not remove the inbound events from the webhook: %s", error)
