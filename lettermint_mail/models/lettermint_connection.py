import logging
import secrets
from datetime import datetime, timezone

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..team_api import TeamApiError, TeamClient

_logger = logging.getLogger(__name__)

# Events that the connection webhook receives. Other modules add events with
# _lettermint_webhook_events().
WEBHOOK_EVENTS = [
    "message.delivered",
    "message.hard_bounced",
    "message.soft_bounced",
    "message.spam_complaint",
    "message.failed",
    "message.suppressed",
    "message.policy_rejected",
    "message.unsubscribed",
    "message.opened",
    "message.clicked",
    "suppression.added",
    "suppression.removed",
]

# Access of the team API token that Odoo keeps. Setup uses the token of the
# administrator once to create this token and the project API token.
TEAM_TOKEN_ABILITIES = [
    "read:projects",
    "read:routes",
    "read:domains",
    "read:webhooks",
    "write:webhooks",
    "read:messages",
    "read:suppressions",
    "write:suppressions",
]


def remove_created(client, paths):
    """Delete API resources that Odoo created, newest first. Each path is deleted once."""
    while paths:
        path = paths.pop()
        try:
            client.delete(path)
        except TeamApiError as error:
            _logger.warning("Could not delete %s in Lettermint: %s", path, error)


def send_test_event(client, webhook_ref):
    try:
        client.post(f"/webhooks/{webhook_ref}/test")
    except TeamApiError as error:
        _logger.info("Lettermint did not send a webhook test event: %s", error)


def parse_api_datetime(value):
    """Convert an ISO 8601 value from the API to a naive UTC datetime."""
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


class LettermintConnection(models.Model):
    _name = "lettermint.connection"
    _description = "Lettermint connection"
    _order = "name, id"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    project_ref = fields.Char("Project ID", required=True, readonly=True, copy=False)
    team_token = fields.Char("Team API token", groups="base.group_system", copy=False)
    team_token_ref = fields.Char(
        "Team API token ID", groups="base.group_system", readonly=True, copy=False
    )
    team_token_expires_at = fields.Datetime("Team API token expiry", readonly=True, copy=False)
    project_token_ref = fields.Char(
        "Project API token ID", groups="base.group_system", readonly=True, copy=False
    )
    webhook_ref = fields.Char("Webhook ID", readonly=True, copy=False)
    webhook_secret = fields.Char("Webhook signing secret", groups="base.group_system", copy=False)
    webhook_key = fields.Char(
        required=True,
        readonly=True,
        copy=False,
        index=True,
        default=lambda self: secrets.token_urlsafe(24),
    )
    webhook_url = fields.Char("Webhook URL", compute="_compute_webhook_url")
    mail_server_ids = fields.One2many(
        "ir.mail_server",
        "lettermint_connection_id",
        string="Outgoing mail servers",
        context={"active_test": False},
    )
    event_ids = fields.One2many("lettermint.event", "connection_id", string="Events")
    event_count = fields.Integer(compute="_compute_event_stats")
    failed_event_count = fields.Integer(compute="_compute_event_stats")
    last_event_at = fields.Datetime("Last event received", compute="_compute_event_stats")
    sync_suppressions = fields.Boolean(
        "Synchronize suppressions",
        default=True,
        help="Keep the Odoo blocklist and the Lettermint suppressions of this project in sync.",
    )
    suppression_ids = fields.One2many("lettermint.suppression", "connection_id")
    suppression_count = fields.Integer(compute="_compute_suppression_count")
    suppression_import_state = fields.Selection(
        [("running", "Running"), ("done", "Done"), ("failed", "Failed")],
        readonly=True,
        copy=False,
    )
    suppression_import_phase = fields.Selection(
        [("lettermint", "Lettermint suppressions"), ("odoo", "Odoo blocklist")],
        readonly=True,
        copy=False,
    )
    suppression_import_attempts = fields.Integer(readonly=True, copy=False)
    suppression_import_started_at = fields.Datetime(readonly=True, copy=False)
    suppression_import_next_at = fields.Datetime(readonly=True, copy=False)
    suppression_import_cursor = fields.Char(readonly=True, copy=False)
    suppression_import_routes = fields.Char(readonly=True, copy=False)
    suppression_import_error = fields.Text(readonly=True, copy=False)
    status_message = fields.Text("Last check", readonly=True, copy=False)
    checked_at = fields.Datetime("Last checked", readonly=True, copy=False)

    @api.depends("webhook_key")
    def _compute_webhook_url(self):
        for connection in self:
            connection.webhook_url = (
                connection.get_base_url().rstrip("/")
                + "/lettermint/webhook/"
                + connection.webhook_key
                if connection.webhook_key
                else False
            )

    def _compute_event_stats(self):
        Event = self.env["lettermint.event"].sudo()
        for connection in self:
            if not isinstance(connection.id, int):
                connection.event_count = connection.failed_event_count = 0
                connection.last_event_at = False
                continue
            domain = [("connection_id", "=", connection.id)]
            connection.event_count = Event.search_count(domain)
            connection.failed_event_count = Event.search_count(domain + [("state", "=", "failed")])
            connection.last_event_at = Event.search(domain, order="id desc", limit=1).create_date

    def _compute_suppression_count(self):
        Suppression = self.env["lettermint.suppression"].sudo()
        for connection in self:
            connection.suppression_count = (
                Suppression.search_count([("connection_id", "=", connection.id)])
                if isinstance(connection.id, int)
                else 0
            )

    def action_import_suppressions(self):
        """Import the suppressions of Lettermint, then export the Odoo blocklist."""
        self.write(
            {
                "suppression_import_state": "running",
                "suppression_import_phase": "lettermint",
                "suppression_import_started_at": fields.Datetime.now(),
                "suppression_import_cursor": False,
                "suppression_import_routes": False,
                "suppression_import_error": False,
                "suppression_import_attempts": 0,
                "suppression_import_next_at": False,
            }
        )
        self.env["lettermint.suppression"]._trigger()
        return True

    def write(self, vals):
        started = self.filtered(lambda connection: not connection.sync_suppressions)
        result = super().write(vals)
        if vals.get("sync_suppressions") and started:
            # Events that arrived while the synchronization was off were ignored. Import again.
            started.action_import_suppressions()
        return result

    def action_open_suppressions(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Lettermint suppressions"),
            "res_model": "lettermint.suppression",
            "view_mode": "list,form",
            "domain": [("connection_id", "=", self.id)],
        }

    # ------------------------------------------------------------------
    # Team API
    # ------------------------------------------------------------------

    def _client(self, token=None):
        self.ensure_one()
        base_url = self.env["ir.config_parameter"].sudo().get_param("lettermint.api_url")
        try:
            return TeamClient(token or self.sudo().team_token, base_url)
        except TeamApiError as error:
            raise UserError(str(error)) from None

    def _webhook_events(self):
        """Return the events of the webhook of this connection."""
        return list(WEBHOOK_EVENTS)

    @api.model
    def _team_token_abilities(self):
        return list(TEAM_TOKEN_ABILITIES)

    def _webhook_payload(self):
        self.ensure_one()
        return {
            "name": self._remote_name(),
            "url": self.webhook_url,
            "events": self._webhook_events(),
            "scope": "project",
            "project_ids": [self.project_ref],
            "enabled": True,
            "delivery_mode_filter": "both",
        }

    @api.model
    def _remote_name(self):
        return ("Odoo " + self.env.cr.dbname)[:255]

    def _webhook_url_is_public(self):
        self.ensure_one()
        return bool(self.webhook_url and self.webhook_url.startswith("https://"))

    def _create_webhook(self, client, created):
        """Create the project webhook and store its signing secret.

        The webhook path is added to created as soon as it exists. The test event is sent after
        the commit, so that Odoo can verify it.
        """
        self.ensure_one()
        if not self._webhook_url_is_public():
            raise UserError(
                _(
                    "Lettermint sends events only to an HTTPS address. Set the Odoo web base URL "
                    "to the public HTTPS address of this database, then create the webhook."
                )
            )
        data = client.post("/webhooks", self._webhook_payload()).get("data") or {}
        if data.get("id"):
            created.append(f"/webhooks/{data['id']}")
        if not data.get("id") or not data.get("secret"):
            raise TeamApiError("Lettermint returned an invalid webhook response.")
        self.sudo().write({"webhook_ref": data["id"], "webhook_secret": data["secret"]})
        self.env.cr.postcommit.add(lambda: send_test_event(client, data["id"]))
        return data

    def _lettermint_after_setup(self, servers):
        """Hook for modules that configure Odoo after setup. servers maps route types to servers."""
        return True

    def _lettermint_before_disconnect(self):
        """Hook for modules that undo their setup changes before Odoo archives the servers."""
        return True

    def _lettermint_remote_paths(self):
        """Return API paths of other resources that Odoo created, to delete on disconnect."""
        return []

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _notify(self, message, kind="success"):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("Lettermint"), "message": message, "type": kind, "sticky": False},
        }

    def action_create_webhook(self):
        self.ensure_one()
        if self.webhook_ref:
            raise UserError(_("This connection already has a webhook."))
        client = self._client()
        created = []
        # If the transaction is rolled back, also delete the webhook in Lettermint.
        self.env.cr.postrollback.add(lambda: remove_created(client, created))
        try:
            self._create_webhook(client, created)
        except TeamApiError as error:
            raise UserError(str(error)) from None
        return self._notify(
            _("Lettermint created the webhook and sent a test event. Refresh to see it arrive.")
        )

    def action_test_webhook(self):
        self.ensure_one()
        if not self.webhook_ref:
            raise UserError(_("Create the webhook first."))
        try:
            self._client().post(f"/webhooks/{self.webhook_ref}/test")
        except TeamApiError as error:
            raise UserError(str(error)) from None
        return self._notify(_("Lettermint sent a test event. Refresh to see it arrive."))

    def action_check(self):
        """Check the token, project and webhook, and store a short report."""
        self.ensure_one()
        client = self._client()
        lines = []
        try:
            project = client.data(f"/projects/{self.project_ref}")
            lines.append(_("Project: %(name)s.", name=project.get("name") or self.project_ref))
            if project.get("delivery_mode") == "sandbox":
                lines.append(
                    _("The project is in sandbox mode. Lettermint does not deliver email.")
                )
            if self.webhook_ref:
                webhook = client.data(f"/webhooks/{self.webhook_ref}")
                if not webhook.get("enabled"):
                    lines.append(_("The webhook is disabled in Lettermint."))
                if webhook.get("url") != self.webhook_url:
                    lines.append(
                        _(
                            "The webhook sends events to %(url)s. Select Update Webhook to use "
                            "the current Odoo address.",
                            url=webhook.get("url"),
                        )
                    )
                missing = set(self._webhook_events()) - set(webhook.get("events") or [])
                if missing:
                    lines.append(_("Select Update Webhook to receive all events."))
                deliveries = (
                    client.get(
                        f"/webhooks/{self.webhook_ref}/deliveries", {"sort": "-created_at"}
                    ).get("data")
                    or []
                )
                last = deliveries[0] if deliveries and isinstance(deliveries[0], dict) else {}
                failed = last.get("status") not in (None, "pending", "success")
                if failed:
                    lines.append(
                        _(
                            "Lettermint could not deliver the last event to Odoo (%(status)s, "
                            "HTTP %(code)s). Check that Odoo is reachable at the webhook address "
                            "and that the server selects this database for it.",
                            status=last.get("status"),
                            code=last.get("http_status_code") or "-",
                        )
                    )
                if (
                    webhook.get("enabled")
                    and webhook.get("url") == self.webhook_url
                    and not missing
                    and not failed
                ):
                    lines.append(_("The webhook is ready."))
            else:
                lines.append(_("No webhook. Odoo does not receive delivery events."))
        except TeamApiError as error:
            lines.append(str(error))
        if self.team_token_expires_at:
            lines.append(
                _(
                    "The team API token expires on %(date)s. Run the setup again before this date.",
                    date=fields.Datetime.to_string(self.team_token_expires_at),
                )
            )
        self.write({"status_message": "\n".join(lines), "checked_at": fields.Datetime.now()})
        return True

    def action_update_webhook(self):
        self.ensure_one()
        if not self.webhook_ref:
            raise UserError(_("Create the webhook first."))
        if not self._webhook_url_is_public():
            raise UserError(_("Lettermint sends events only to an HTTPS address."))
        payload = self._webhook_payload()
        try:
            self._client().put(
                f"/webhooks/{self.webhook_ref}",
                {key: payload[key] for key in ("url", "events", "enabled")},
            )
        except TeamApiError as error:
            raise UserError(str(error)) from None
        self.action_check()
        return True

    def action_open_events(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Lettermint events"),
            "res_model": "lettermint.event",
            "view_mode": "list,form",
            "domain": [("connection_id", "=", self.id)],
            "context": {"default_connection_id": self.id},
        }

    def action_disconnect(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Disconnect Lettermint"),
            "res_model": "lettermint.disconnect",
            "view_mode": "form",
            "target": "new",
            "context": {"default_connection_id": self.id},
        }
