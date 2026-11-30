import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from ..models.lettermint_connection import parse_api_datetime, remove_created
from ..team_api import TeamApiError, TeamClient

_logger = logging.getLogger(__name__)


class SetupOption(models.TransientModel):
    _name = "lettermint.setup.option"
    _description = "Lettermint setup option"
    _order = "sequence, name, id"

    setup_id = fields.Many2one("lettermint.setup", required=True, ondelete="cascade")
    kind = fields.Selection(
        [("project", "Project"), ("route", "Route"), ("domain", "Domain")], required=True
    )
    ref = fields.Char(required=True)
    name = fields.Char(required=True)
    sequence = fields.Integer()
    project_ref = fields.Char()
    route_type = fields.Char()
    slug = fields.Char()
    is_default = fields.Boolean()
    delivery_mode = fields.Char()


class Setup(models.TransientModel):
    _name = "lettermint.setup"
    _description = "Set up Lettermint"

    step = fields.Selection([("token", "Token"), ("project", "Project")], default="token")
    # The administrator enters the token in setup_token. Odoo stores it in setup_token_value and
    # never sends it back to the browser. Odoo removes it after use, after an error, and with a
    # scheduled action when the wizard is closed without a result.
    setup_token = fields.Char(
        "Team API token", compute="_compute_setup_token", inverse="_inverse_setup_token"
    )
    setup_token_value = fields.Char(groups="base.group_system", copy=False)
    option_ids = fields.One2many("lettermint.setup.option", "setup_id")
    project_option_id = fields.Many2one(
        "lettermint.setup.option",
        "Project",
        domain="[('setup_id', '=', id), ('kind', '=', 'project')]",
    )
    project_ref = fields.Char(related="project_option_id.ref")
    project_sandbox = fields.Boolean(compute="_compute_project_sandbox")
    route_option_id = fields.Many2one(
        "lettermint.setup.option",
        "Route for business email",
        domain="[('setup_id', '=', id), ('kind', '=', 'route'), "
        "('route_type', '=', 'transactional'), ('project_ref', '=', project_ref)]",
    )
    broadcast_option_id = fields.Many2one(
        "lettermint.setup.option",
        "Route for campaigns",
        domain="[('setup_id', '=', id), ('kind', '=', 'route'), "
        "('route_type', '=', 'broadcast'), ('project_ref', '=', project_ref)]",
    )
    domain_option_id = fields.Many2one(
        "lettermint.setup.option",
        "Sender domain",
        domain="[('setup_id', '=', id), ('kind', '=', 'domain')]",
    )
    show_campaigns = fields.Boolean(compute="_compute_show_campaigns")
    webhook_url = fields.Char(compute="_compute_webhook_url")
    webhook_possible = fields.Boolean(compute="_compute_webhook_url")
    consent = fields.Boolean("Allow email data transfer")
    error_message = fields.Text(readonly=True)

    def _compute_setup_token(self):
        self.setup_token = False

    def _inverse_setup_token(self):
        for setup in self:
            if setup.setup_token:
                setup.setup_token_value = setup.setup_token.strip()
        # Do not return the entered value in the response to the browser.
        self.invalidate_recordset(["setup_token"])

    @api.model
    def _token_models(self):
        """Return the wizards that keep a setup token while they are open."""
        return ["lettermint.setup", "lettermint.disconnect"]

    @api.model
    def _cron_remove_unused_tokens(self):
        limit = fields.Datetime.now() - timedelta(minutes=15)
        for model in self._token_models():
            self.env[model].sudo().search(
                [("setup_token_value", "!=", False), ("write_date", "<", limit)]
            ).write({"setup_token_value": False})

    @api.depends("project_option_id")
    def _compute_project_sandbox(self):
        for setup in self:
            setup.project_sandbox = setup.project_option_id.delivery_mode == "sandbox"

    def _compute_show_campaigns(self):
        # lettermint_mass_mailing shows the campaign route.
        self.show_campaigns = False

    def _compute_webhook_url(self):
        url = self.get_base_url().rstrip("/") + "/lettermint/webhook/..."
        for setup in self:
            setup.webhook_url = url
            setup.webhook_possible = url.startswith("https://")

    @api.onchange("project_option_id")
    def _onchange_project_option_id(self):
        routes = self.option_ids.filtered(
            lambda option: option.kind == "route" and option.project_ref == self.project_ref
        )
        transactional = routes.filtered(lambda option: option.route_type == "transactional")
        broadcast = routes.filtered(lambda option: option.route_type == "broadcast")
        self.route_option_id = transactional.filtered("is_default")[:1] or transactional[:1]
        self.broadcast_option_id = (
            (broadcast.filtered("is_default")[:1] or broadcast[:1])
            if self.show_campaigns
            else False
        )

    # ------------------------------------------------------------------

    def _check_admin(self):
        if not self.env.user.has_group("base.group_system"):
            raise AccessError(_("Only administrators can set up Lettermint."))

    def _client(self):
        base_url = self.env["ir.config_parameter"].sudo().get_param("lettermint.api_url")
        return TeamClient(self.setup_token_value or "", base_url)

    def _reopen(self):
        return {
            "type": "ir.actions.act_window",
            "name": _("Set up Lettermint"),
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
        }

    def _fail(self, error):
        """Show the error in the wizard and remove the setup token from the database.

        Odoo saves the wizard before it calls a button method. A raised error would roll back
        the removal, so the error is returned in the form instead.
        """
        self.write({"setup_token_value": False, "error_message": str(error), "step": "token"})
        return self._reopen()

    def action_load(self):
        """Load the projects, routes, and verified domains of the team."""
        self.ensure_one()
        self._check_admin()
        try:
            client = self._client()
            projects = client.list("/projects")
            routes = {
                project["id"]: client.list(f"/projects/{project['id']}/routes")
                for project in projects
                if project.get("id")
            }
            domains = client.list("/domains", {"filter[status]": "verified"})
            if not projects:
                raise UserError(_("Create a project in Lettermint first."))
            if not domains:
                raise UserError(_("Verify a sender domain in Lettermint first."))
        except (TeamApiError, UserError) as error:
            return self._fail(error)
        options = [
            {
                "kind": "project",
                "ref": project["id"],
                "name": project.get("name") or project["id"],
                "delivery_mode": project.get("delivery_mode"),
            }
            for project in projects
            if project.get("id")
        ]
        for project_ref, project_routes in routes.items():
            for route in project_routes:
                if route.get("route_type") not in ("transactional", "broadcast"):
                    continue
                options.append(
                    {
                        "kind": "route",
                        "ref": route["id"],
                        "name": "%s (%s)" % (route.get("name") or route["slug"], route["slug"]),
                        "project_ref": project_ref,
                        "route_type": route["route_type"],
                        "slug": route["slug"],
                        "is_default": bool(route.get("is_default")),
                        "sequence": 0 if route.get("is_default") else 10,
                    }
                )
        options += [
            {"kind": "domain", "ref": domain["id"], "name": domain["domain"]}
            for domain in domains
            if domain.get("id") and domain.get("domain")
        ]
        previous = {
            field: self[field].ref
            for field in (
                "project_option_id",
                "route_option_id",
                "broadcast_option_id",
                "domain_option_id",
            )
        }
        self.option_ids.unlink()
        self.write(
            {
                "option_ids": [(0, 0, values) for values in options],
                "step": "project",
                "error_message": False,
            }
        )
        if previous["project_option_id"]:
            # The token was entered again after an error. Keep the selections that still exist.
            for field, ref in previous.items():
                match = self.option_ids.filtered(lambda option, ref=ref: option.ref == ref)
                self[field] = match[:1]
            return self._reopen()
        projects = self.option_ids.filtered(lambda option: option.kind == "project")
        if len(projects) == 1:
            self.project_option_id = projects
            self._onchange_project_option_id()
        company_domain = (self.env.company.email or "").rpartition("@")[2].lower()
        domain_options = self.option_ids.filtered(lambda option: option.kind == "domain")
        self.domain_option_id = domain_options.filtered(
            lambda option: option.name.lower() == company_domain
        )[:1] or (domain_options if len(domain_options) == 1 else False)
        return self._reopen()

    def _check_domain(self, client):
        data = client.data(f"/domains/{self.domain_option_id.ref}", {"include": "projects"})
        projects = data.get("projects")
        if isinstance(projects, list) and projects:
            if self.project_ref not in [project.get("id") for project in projects]:
                raise UserError(
                    _(
                        "In Lettermint, %(domain)s is limited to other projects. Select another "
                        "domain, or allow this project to use it.",
                        domain=self.domain_option_id.name,
                    )
                )

    def _server_sequence(self):
        sequences = (
            self.env["ir.mail_server"].sudo().search([("active", "=", True)]).mapped("sequence")
        )
        return min(sequences + [10]) - 1

    def action_connect(self):
        self.ensure_one()
        self._check_admin()
        try:
            if not self.project_option_id or not self.route_option_id or not self.domain_option_id:
                raise UserError(
                    _("Select a project, a route for business email, and a sender domain.")
                )
            if not self.consent:
                raise UserError(_("Read the data transfer notice and allow the transfer first."))
            if not self.setup_token_value:
                raise UserError(_("Enter the team API token again."))
            if (
                self.env["lettermint.connection"]
                .sudo()
                .with_context(active_test=False)
                .search_count([("project_ref", "=", self.project_ref)])
            ):
                raise UserError(
                    _(
                        "Odoo is already connected to this project. Disconnect it first to set "
                        "it up again."
                    )
                )
            client = self._client()
        except (TeamApiError, UserError) as error:
            return self._fail(error)
        created = []
        # If the transaction is rolled back later, also remove what Odoo created in Lettermint.
        self.env.cr.postrollback.add(lambda: remove_created(client, created))
        try:
            with self.env.cr.savepoint():
                connection, _servers = self._connect(client, created)
                connection.action_check()
        except (TeamApiError, UserError) as error:
            remove_created(client, created)
            return self._fail(error)
        # Odoo keeps the setup token only while the wizard needs it.
        self.write({"setup_token_value": False, "error_message": False})
        return {
            "type": "ir.actions.act_window",
            "name": _("Lettermint connection"),
            "res_model": "lettermint.connection",
            "res_id": connection.id,
            "view_mode": "form",
            "target": "current",
        }

    def _connect(self, client, created):
        """Create the tokens, connection, servers, and webhook. Add each created API path."""
        Connection = self.env["lettermint.connection"].sudo()
        self._check_domain(client)
        name = Connection._remote_name()
        project_token = (
            client.post(f"/projects/{self.project_ref}/api-tokens", {"name": name}).get("data")
            or {}
        )
        if not project_token.get("token") or not project_token.get("id"):
            raise TeamApiError("Lettermint returned an invalid token response.")
        created.append(f"/projects/{self.project_ref}/api-tokens/{project_token['id']}")
        team_token = (
            client.post(
                "/team/api-tokens",
                {"name": name, "abilities": Connection._team_token_abilities()},
            ).get("data")
            or {}
        )
        if not team_token.get("token") or not team_token.get("id"):
            raise TeamApiError("Lettermint returned an invalid token response.")
        created.append(f"/team/api-tokens/{team_token['id']}")

        connection = Connection.create(
            {
                "name": self.project_option_id.name,
                "project_ref": self.project_ref,
                "team_token": team_token["token"],
                "team_token_ref": team_token["id"],
                "team_token_expires_at": parse_api_datetime(team_token.get("expires_at")),
                "project_token_ref": project_token["id"],
            }
        )
        sequence = self._server_sequence()
        server_values = {
            "smtp_authentication": "lettermint",
            "lettermint_token": project_token["token"],
            "lettermint_consent": True,
            "lettermint_connection_id": connection.id,
            "from_filter": self.domain_option_id.name,
        }
        Server = self.env["ir.mail_server"].sudo()
        servers = {
            "transactional": Server.create(
                dict(
                    server_values,
                    name=_("Lettermint (%(project)s)", project=connection.name),
                    lettermint_route=self.route_option_id.slug,
                    sequence=sequence,
                )
            )
        }
        if self.show_campaigns and self.broadcast_option_id:
            servers["broadcast"] = Server.create(
                dict(
                    server_values,
                    name=_("Lettermint campaigns (%(project)s)", project=connection.name),
                    lettermint_route=self.broadcast_option_id.slug,
                    sequence=sequence + 50,
                )
            )
        if connection._webhook_url_is_public():
            connection._create_webhook(client, created)
        self.env["ir.config_parameter"].sudo().set_param(
            "base_setup.default_external_email_server", True
        )
        connection._lettermint_after_setup(servers)
        connection.action_import_suppressions()
        return connection, servers
