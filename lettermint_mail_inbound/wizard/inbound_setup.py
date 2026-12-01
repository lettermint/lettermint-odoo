import re

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from odoo.addons.lettermint_mail.models.lettermint_connection import remove_created
from odoo.addons.lettermint_mail.team_api import TeamApiError, TeamClient

from ..models.lettermint_connection import MX_HOST

DOMAIN_PATTERN = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
LETTERMINT_DOMAINS = ("lettermint.app", "lettermint.mx", "lettermint.co", "lettermint.dev")


class InboundSetup(models.TransientModel):
    _name = "lettermint.inbound.setup"
    _description = "Set up incoming email through Lettermint"

    connection_id = fields.Many2one("lettermint.connection", required=True, ondelete="cascade")
    domain = fields.Char(
        "Incoming email domain",
        help="Lettermint receives all email for this domain. Use a domain that only Odoo uses, "
        "for example replies.example.com.",
    )
    use_as_alias_domain = fields.Boolean(
        "Use as Odoo alias domain",
        default=True,
        help="Odoo sends replies and alias email to this domain. Odoo keeps the sender address of "
        "notifications on the sending domain.",
    )
    move_aliases = fields.Boolean(
        "Move existing aliases",
        default=True,
        help="Move the aliases of the current alias domain, such as sales@ or jobs@, to the new "
        "domain.",
    )
    mx_host = fields.Char(default=MX_HOST, readonly=True)
    confirm_mx = fields.Boolean(
        "I will point the MX record of this domain to Lettermint",
        help="All email for this domain then goes to Lettermint and Odoo. Email to mailboxes on "
        "this domain stops arriving at your current email provider.",
    )
    # Write-only, like in the main setup.
    setup_token = fields.Char(
        "Team API token", compute="_compute_setup_token", inverse="_inverse_setup_token"
    )
    setup_token_value = fields.Char(groups="base.group_system", copy=False)
    error_message = fields.Text(readonly=True)

    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        connection = self.env["lettermint.connection"].browse(
            values.get("connection_id") or self.env.context.get("default_connection_id")
        )
        sending = connection.exists() and connection._sending_domains()
        if "domain" in fields_list and sending and not values.get("domain"):
            values["domain"] = "replies." + sending[0]
        return values

    def _compute_setup_token(self):
        self.setup_token = False

    def _inverse_setup_token(self):
        for setup in self:
            if setup.setup_token:
                setup.setup_token_value = setup.setup_token.strip()
        self.invalidate_recordset(["setup_token"])

    def _reopen(self):
        return {
            "type": "ir.actions.act_window",
            "name": _("Set up incoming email"),
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }

    def _fail(self, error):
        self.write({"setup_token_value": False, "error_message": str(error)})
        return self._reopen()

    def _normalized_domain(self, connection):
        domain = (self.domain or "").strip().lower().rstrip(".")
        if not DOMAIN_PATTERN.match(domain):
            raise UserError(_("Enter a domain name, for example replies.example.com."))
        if any(domain == name or domain.endswith("." + name) for name in LETTERMINT_DOMAINS):
            raise UserError(
                _("Enter a domain that you control. Lettermint domains cannot be used.")
            )
        mailboxes = {
            address.rpartition("@")[2].lower()
            for address in (self.env.company.email, self.env.user.email)
            if address and "@" in address
        }
        if domain in set(connection._sending_domains()) | mailboxes:
            raise UserError(
                _(
                    "%(domain)s receives email for mailboxes or sends email. Use a separate domain "
                    "for incoming Odoo email, for example replies.%(domain)s.",
                    domain=domain,
                )
            )
        return domain

    def action_setup(self):
        self.ensure_one()
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only administrators can set up incoming email."))
        connection = self.connection_id.sudo()
        try:
            domain = self._normalized_domain(connection)
            if connection.inbound_route_ref:
                raise UserError(_("Incoming email is already set up for this connection."))
            if not connection.webhook_ref:
                raise UserError(
                    _(
                        "Incoming email needs the webhook of the connection. Set the Odoo web base "
                        "URL to a public HTTPS address and select Create Webhook first."
                    )
                )
            if not self.confirm_mx:
                raise UserError(
                    _(
                        "Confirm that the MX record of %(domain)s can point to Lettermint.",
                        domain=domain,
                    )
                )
            if not self.setup_token_value:
                raise UserError(_("Enter a team API token with full access."))
            client = TeamClient(
                self.setup_token_value,
                self.env["ir.config_parameter"].sudo().get_param("lettermint.api_url"),
            )
        except (TeamApiError, UserError) as error:
            return self._fail(error)
        created = []
        # If the transaction is rolled back later, also delete the route in Lettermint.
        self.env.cr.postrollback.add(lambda: remove_created(client, created))
        try:
            with self.env.cr.savepoint():
                self._create_inbound(client, connection, domain, created)
        except (TeamApiError, UserError) as error:
            remove_created(client, created)
            return self._fail(error)
        self.write({"setup_token_value": False, "error_message": False})
        return {
            "type": "ir.actions.act_window",
            "name": _("Lettermint connection"),
            "res_model": "lettermint.connection",
            "res_id": connection.id,
            "view_mode": "form",
            "target": "current",
        }

    def _use_alias_domain(self, connection, domain):
        """Make the domain the alias domain of the company. Keep notifications on the sending
        domain, because Lettermint sends only from verified domains."""
        company = self.env.company.sudo()
        AliasDomain = self.env["mail.alias.domain"].sudo()
        previous = company.alias_domain_id
        alias_domain = AliasDomain.search([("name", "=", domain)], limit=1) or AliasDomain.create(
            {"name": domain}
        )
        sending = connection._sending_domains()
        sender = previous.default_from_email or ""
        if sender.rpartition("@")[2].lower() not in sending:
            local = (previous.default_from or "notifications").partition("@")[0]
            sender = f"{local}@{sending[0]}"
        alias_domain.default_from = sender
        company.alias_domain_id = alias_domain
        if self.move_aliases and previous:
            self.env["mail.alias"].sudo().search([("alias_domain_id", "=", previous.id)]).write(
                {"alias_domain_id": alias_domain.id}
            )
        connection.write(
            {
                "inbound_company_id": company.id,
                "inbound_alias_domain_id": alias_domain.id,
                "inbound_previous_alias_domain_id": previous.id,
            }
        )

    def _create_inbound(self, client, connection, domain, created):
        route = (
            client.post(
                f"/projects/{connection.project_ref}/routes",
                {"name": "Odoo incoming email", "route_type": "inbound", "inbound_domain": domain},
            ).get("data")
            or {}
        )
        if not route.get("id") or not route.get("slug"):
            raise TeamApiError("Lettermint returned an invalid route response.")
        created.append(f"/routes/{route['id']}")
        connection.write(
            {
                "inbound_route_ref": route["id"],
                "inbound_route_slug": route["slug"],
                "inbound_domain": domain,
                "inbound_verified": bool(route.get("inbound_domain_verified_at")),
            }
        )
        if self.use_as_alias_domain:
            self._use_alias_domain(connection, domain)
        try:
            client.post(f"/routes/{route['id']}/verify-inbound-domain")
            connection.inbound_verified = True
        except TeamApiError as error:
            # The MX record is usually not ready yet. Lettermint checks it again later.
            if error.status != 422:
                raise
        # Change the webhook last. A failure before this point leaves it unchanged.
        client.put(f"/webhooks/{connection.webhook_ref}", {"events": connection._webhook_events()})
        connection.action_check()
