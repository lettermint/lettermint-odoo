"""Keep the Odoo blocklist and the Lettermint suppressions of a connection in sync.

Lettermint to Odoo: a suppression in Lettermint adds the address to the Odoo blocklist. When the
last Lettermint suppression of the address is removed, Odoo removes the address again, but only
when a Lettermint suppression put it on the blocklist.

Odoo to Lettermint: an address on the Odoo blocklist becomes a manual project suppression for
broadcast email, unless a team or project suppression of Lettermint already covers campaign
email. When Odoo removes the address, Odoo deletes only the suppressions that it created. Bounce
and complaint suppressions of Lettermint stay.

A record of origin "odoo" is one suppression that Odoo created or is about to create. A record of
origin "lettermint" is one suppression that Lettermint reported. A record in state "deleted" is
kept for some days, so that a late or repeated event of the same suppression changes nothing.

The import compares both sides completely. It also corrects changes that were made while the
synchronization was off.
"""

import logging
import re
from datetime import datetime, timedelta, timezone

import psycopg2

from odoo import _, api, fields, models, modules, tools
from odoo.exceptions import UserError

from ..team_api import TeamApiError

_logger = logging.getLogger(__name__)

PUSH_BATCH = 200
DELETE_BATCH = 100
IMPORT_PAGES_PER_RUN = 20
EXPORT_PER_RUN = 2000
MAX_ATTEMPTS = 5
RETRY_DELAYS = [1, 5, 30, 120]
RATE_LIMIT_PAUSE = timedelta(minutes=1)
STALE_POSTING = timedelta(minutes=10)
# A suppression that Odoo looks up was created at most this long before the Odoo record.
LOOKUP_MARGIN = timedelta(minutes=10)
TOMBSTONE_DAYS = 7
# The blocklist change comes from Lettermint. Do not send it back.
SKIP_PUSH = "lettermint_skip_suppression_push"
# Lettermint refuses addresses with these dot errors in the local part.
INVALID_LOCAL_PART = re.compile(r"^\.|\.\.|\.$")
# Suppressions that keep campaign email away from an address in every route of the project.
COVERING_SCOPES = (False, "team", "project")
COVERING_APPLIES_TO = (False, "all", "broadcast")


class RateLimited(Exception):
    """Lettermint asked Odoo to wait. The next run continues."""


def rate_limit(error):
    """Return RateLimited for a 429 response, so that the caller can stop the run."""
    return RateLimited() if isinstance(error, TeamApiError) and error.status == 429 else None


def accepted_by_lettermint(email):
    local, _sep, domain = (email or "").rpartition("@")
    return bool(local and domain and "." in domain and not INVALID_LOCAL_PART.search(local))


def retry_delay(attempts):
    return timedelta(minutes=RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1])


def parse_created_at(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


class LettermintSuppression(models.Model):
    _name = "lettermint.suppression"
    _description = "Lettermint suppression"
    _order = "id desc"
    _rec_name = "email"

    connection_id = fields.Many2one(
        "lettermint.connection", required=True, ondelete="cascade", index=True, readonly=True
    )
    email = fields.Char(required=True, index=True, readonly=True)
    ref = fields.Char("Suppression ID", readonly=True)
    origin = fields.Selection(
        [("lettermint", "Lettermint"), ("odoo", "Odoo blocklist")], required=True, readonly=True
    )
    reason = fields.Char(readonly=True)
    scope = fields.Char(readonly=True)
    applies_to = fields.Char(readonly=True)
    blocked_by_lettermint = fields.Boolean(
        readonly=True,
        help="The address is on the Odoo blocklist because of this suppression.",
    )
    posted = fields.Boolean(
        readonly=True,
        help="Lettermint created this suppression, or the result of the request is unknown.",
    )
    seen_at = fields.Datetime("Last seen in an import", readonly=True)
    state = fields.Selection(
        [
            ("synced", "Synchronized"),
            ("push", "To add in Lettermint"),
            ("posting", "Adding in Lettermint"),
            ("delete", "To delete in Lettermint"),
            ("deleted", "Deleted"),
            ("failed", "Failed"),
        ],
        default="synced",
        required=True,
        index=True,
        readonly=True,
    )
    attempts = fields.Integer(readonly=True)
    next_attempt_at = fields.Datetime(readonly=True)
    error = fields.Text(readonly=True)

    if hasattr(models, "Constraint"):
        _unique_ref = models.Constraint(
            "UNIQUE(connection_id, ref)", "Each Lettermint suppression is stored once."
        )
    else:
        _sql_constraints = [
            (
                "unique_ref",
                "UNIQUE(connection_id, ref)",
                "Each Lettermint suppression is stored once.",
            )
        ]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _blocklist(self, email):
        return (
            self.env["mail.blacklist"]
            .sudo()
            .with_context(active_test=False)
            .search([("email", "=", email)], limit=1)
        )

    def _block(self, email, message):
        self.env["mail.blacklist"].sudo().with_context(**{SKIP_PUSH: True})._add(
            email, message=message
        )

    def _unblock(self, email, message):
        self.env["mail.blacklist"].sudo().with_context(**{SKIP_PUSH: True})._remove(
            email, message=message
        )

    @api.model
    def _connections(self):
        return (
            self.env["lettermint.connection"]
            .sudo()
            .search([("sync_suppressions", "=", True), ("team_token", "!=", False)])
        )

    @api.model
    def _trigger(self, at=None):
        # The public user changes the blocklist on an unsubscribe page.
        self.env.ref("lettermint_mail.ir_cron_lettermint_suppressions").sudo()._trigger(at)

    def _commit(self):
        if not modules.module.current_test:
            self.env.cr.commit()

    def _safe_write(self, values):
        """Write values on each record. Skip a record that a user changed at the same time."""
        for record in self:
            try:
                with self.env.cr.savepoint():
                    record.write(values)
            except psycopg2.Error:
                continue

    def _fail(self, error, state=None):
        now = fields.Datetime.now()
        for record in self:
            attempts = record.attempts + 1
            record._safe_write(
                {
                    "attempts": attempts,
                    "state": "failed" if attempts >= MAX_ATTEMPTS else (state or record.state),
                    "next_attempt_at": now + retry_delay(attempts),
                    "error": str(error)[:2000],
                }
            )

    def _covers_campaigns(self):
        """Return the active Lettermint records that block campaign email in every route."""
        return self.filtered(
            lambda record: (
                record.origin == "lettermint"
                and record.state == "synced"
                and record.scope in COVERING_SCOPES
                and record.applies_to in COVERING_APPLIES_TO
            )
        )

    # ------------------------------------------------------------------
    # Lettermint to Odoo
    # ------------------------------------------------------------------

    @api.model
    def _from_lettermint(self, connection, item, context=None, message=True, seen_at=False):
        """Mirror one Lettermint suppression. Return False when Odoo ignores it."""
        context = context if isinstance(context, dict) else {}
        if item.get("type") != "email" or not isinstance(item.get("value"), str):
            return False
        email = tools.email_normalize(item["value"])
        ref = item.get("id") or item.get("suppression_id")
        if not email or not isinstance(ref, str):
            return False
        Suppression = self.sudo()
        known = Suppression.search([("connection_id", "=", connection.id), ("ref", "=", ref)])
        if known:
            # A repeated event, a suppression that Odoo created, or a deleted suppression.
            if seen_at:
                known.filtered(lambda record: record.state != "deleted").seen_at = seen_at
            return True
        scope = item.get("scope") or context.get("scope") or False
        project = item.get("project_id") or context.get("project_id")
        applies_to = item.get("applies_to") or False
        if (
            item.get("reason") == "manual"
            and applies_to == "broadcast"
            and scope == "project"
            and project in (None, connection.project_ref)
        ):
            own = Suppression.search(
                [
                    ("connection_id", "=", connection.id),
                    ("email", "=", email),
                    ("origin", "=", "odoo"),
                    ("ref", "=", False),
                    ("state", "!=", "deleted"),
                    "|",
                    ("posted", "=", True),
                    ("state", "=", "posting"),
                ],
                order="id",
                limit=1,
            )
            if own:
                # Lettermint reports the suppression that Odoo created.
                own.write({"ref": ref, "seen_at": seen_at or own.seen_at})
                return True
        blocked = not self._blocklist(email).active
        if blocked:
            self._block(
                email,
                _("Lettermint suppressed this address (%(reason)s).", reason=item.get("reason"))
                if message
                else None,
            )
        Suppression.create(
            {
                "connection_id": connection.id,
                "email": email,
                "ref": ref,
                "origin": "lettermint",
                "reason": item.get("reason"),
                "scope": scope,
                "applies_to": applies_to,
                "blocked_by_lettermint": blocked,
                "seen_at": seen_at,
            }
        )
        return True

    @api.model
    def _removed_in_lettermint(self, connection, item):
        ref = item.get("suppression_id") or item.get("id")
        if not isinstance(ref, str):
            return False
        Suppression = self.sudo()
        record = Suppression.search(
            [("connection_id", "=", connection.id), ("ref", "=", ref)], limit=1
        )
        if not record:
            # The removal arrived before the addition. Keep the ID, so that the addition is
            # ignored when it arrives.
            email = tools.email_normalize(item.get("value") or "")
            if email:
                Suppression.create(
                    {
                        "connection_id": connection.id,
                        "email": email,
                        "ref": ref,
                        "origin": "lettermint",
                        "state": "deleted",
                    }
                )
            return False
        if record.state == "deleted":
            return True
        was_blocker = record.origin == "lettermint" and record.blocked_by_lettermint
        email = record.email
        record.write({"state": "deleted", "blocked_by_lettermint": False, "error": False})
        remaining = Suppression.search(
            [
                ("email", "=", email),
                ("origin", "=", "lettermint"),
                ("state", "=", "synced"),
                ("connection_id.sync_suppressions", "=", True),
            ]
        )
        if not self._blocklist(email).active:
            return True
        if was_blocker:
            if remaining:
                # Another Lettermint suppression still applies. It now holds the block.
                remaining[:1].blocked_by_lettermint = True
            else:
                self._unblock(email, _("Lettermint removed the suppression of this address."))
        elif record.origin == "lettermint":
            # The address stays on the Odoo blocklist for its own reason. Make sure Lettermint
            # still suppresses campaign email for it.
            self._blocklist_added([email], connections=connection)
        return True

    # ------------------------------------------------------------------
    # Odoo to Lettermint
    # ------------------------------------------------------------------

    @api.model
    def _blocklist_added(self, emails, connections=None):
        connections = self._connections() if connections is None else connections
        emails = list({tools.email_normalize(email) for email in emails} - {False})
        if not connections or not emails:
            return
        Suppression = self.sudo()
        records = Suppression.search(
            [
                ("connection_id", "in", connections.ids),
                ("email", "in", emails),
                ("state", "!=", "deleted"),
            ]
        )
        by_key = records.grouped(lambda record: (record.connection_id.id, record.email))
        to_create = []
        for connection in connections:
            for email in emails:
                existing = by_key.get((connection.id, email), Suppression)
                own = existing.filtered(lambda record: record.origin == "odoo")
                for record in own.filtered(lambda record: record.state == "delete"):
                    # The removal is not sent yet. Cancel it.
                    record.write(
                        {
                            "state": "synced" if record.ref or record.posted else "push",
                            "attempts": 0,
                            "next_attempt_at": False,
                        }
                    )
                if own or existing._covers_campaigns():
                    continue
                to_create.append(
                    {
                        "connection_id": connection.id,
                        "email": email,
                        "origin": "odoo",
                        "state": "push",
                    }
                )
        Suppression.create(to_create)
        self._trigger()

    @api.model
    def _blocklist_removed(self, emails, connections=None):
        connections = self._connections() if connections is None else connections
        emails = list({tools.email_normalize(email) for email in emails} - {False})
        if not emails or not connections:
            return
        records = self.sudo().search(
            [
                ("connection_id", "in", connections.ids),
                ("email", "in", emails),
                ("state", "!=", "deleted"),
            ]
        )
        # The administrator unblocked the address in Odoo. A later removal in Lettermint must not
        # change the blocklist again.
        records.filtered(lambda record: record.origin == "lettermint").write(
            {"blocked_by_lettermint": False}
        )
        own = records.filtered(lambda record: record.origin == "odoo")
        # A request can be running. Odoo checks in Lettermint before it deletes.
        own.filtered(lambda record: record.state == "posting").write({"posted": True})
        own.filtered(lambda record: not record.posted and not record.ref).unlink()
        own.exists().write({"state": "delete", "attempts": 0, "next_attempt_at": False})
        self._trigger()

    @api.model
    def _due(self, state, limit):
        now = fields.Datetime.now()
        return self.sudo().search(
            [
                ("state", "=", state),
                ("connection_id.sync_suppressions", "=", True),
                "|",
                ("next_attempt_at", "=", False),
                ("next_attempt_at", "<=", now),
            ],
            order="id",
            limit=limit,
        )

    @api.model
    def _recover_stale(self):
        """Send again what Odoo was sending when a run stopped. Lettermint skips a duplicate."""
        self.sudo().search(
            [
                ("state", "=", "posting"),
                ("write_date", "<", fields.Datetime.now() - STALE_POSTING),
            ]
        ).write({"state": "push", "posted": True})

    def _post(self, connection, records):
        """Send one batch of records in state posting. Raise RateLimited when Lettermint asks
        to wait. Every record leaves the state posting, unless a user changed it."""
        try:
            body = connection._client().post(
                "/suppressions",
                {
                    "emails": records.mapped("email"),
                    "reason": "manual",
                    "scope": "project",
                    "project_id": connection.project_ref,
                    "applies_to": "broadcast",
                },
            )
        except TeamApiError as error:
            posting = records.filtered(lambda record: record.state == "posting")
            if error.status == 429:
                posting._safe_write({"state": "push"})
                raise RateLimited() from None
            if error.status == 422:
                # Lettermint checks every address before it creates one.
                if len(records) == 1:
                    posting._safe_write({"state": "failed", "error": str(error)[:2000]})
                    return
                # Send each address alone to find the refused one.
                for index, record in enumerate(records):
                    try:
                        self._post(connection, record)
                    except RateLimited:
                        records[index:].filtered(
                            lambda record: record.state == "posting"
                        )._safe_write({"state": "push"})
                        raise
                return
            if not error.status or error.status >= 500:
                # The result is unknown. The suppression can exist.
                posting._safe_write({"posted": True})
            posting._fail(error, state="push")
            return
        except Exception as error:  # the result is unknown
            posting = records.filtered(lambda record: record.state == "posting")
            posting._safe_write({"posted": True})
            posting._fail(error, state="push")
            return
        result = body.get("data") if isinstance(body.get("data"), dict) else {}
        skipped = {tools.email_normalize(email) for email in result.get("skipped") or []}
        for record in records:
            try:
                with self.env.cr.savepoint():
                    if record.state != "posting":
                        continue
                    if record.email in skipped and not record.posted and not record.ref:
                        # A suppression existed before. Odoo did not create it and does not
                        # delete it later.
                        record.unlink()
                    else:
                        record.write(
                            {"state": "synced", "posted": True, "attempts": 0, "error": False}
                        )
            except psycopg2.Error:
                # A user changed the address during the request. The next run handles it.
                continue

    @api.model
    def _push(self):
        records = self._due("push", PUSH_BATCH)
        for connection, batch in records.grouped("connection_id").items():
            refused = batch.filtered(lambda record: not accepted_by_lettermint(record.email))
            refused.write(
                {"state": "failed", "error": _("Lettermint does not accept this address.")}
            )
            batch -= refused
            if not batch:
                continue
            # Save the state before the request, so that a change during the request is safe.
            batch.write({"state": "posting"})
            self._commit()
            self._post(connection, batch)
            self._commit()
        return len(records) == PUSH_BATCH

    def _find_ref(self, client):
        """Find the suppression that Odoo created. Return its ID, or False when none exists.

        Only a suppression created after the Odoo record can be Odoo's. Raise UserError when more
        than one suppression matches, because Odoo cannot tell which one it created.
        """
        self.ensure_one()
        items = client.list(
            "/suppressions",
            {
                "filter[value]": self.email,
                "filter[scope]": "project",
                "filter[project_id]": self.connection_id.project_ref,
                "filter[reason]": "manual",
            },
        )
        earliest = self.create_date - LOOKUP_MARGIN
        matches = [
            item.get("id")
            for item in items
            if tools.email_normalize(item.get("value") or "") == self.email
            and item.get("applies_to") == "broadcast"
            and item.get("type") == "email"
            and (parse_created_at(item.get("created_at")) or earliest) >= earliest
        ]
        if len(matches) > 1:
            raise UserError(
                _(
                    "More than one manual suppression of %(email)s exists in the project. Delete "
                    "the suppression in Lettermint.",
                    email=self.email,
                )
            )
        return matches[0] if matches else False

    @api.model
    def _delete(self):
        records = self._due("delete", DELETE_BATCH)
        for record in records:
            try:
                client = record.connection_id._client()
                ref = record.ref
                if not ref and record.posted:
                    ref = record._find_ref(client)
                if ref:
                    try:
                        client.delete(f"/suppressions/{ref}")
                    except TeamApiError as error:
                        if error.status != 404:
                            raise
            except TeamApiError as error:
                if rate_limit(error):
                    raise rate_limit(error) from None
                _logger.warning("A Lettermint suppression could not be deleted: %s", error)
                record._fail(error)
            except UserError as error:
                record._safe_write({"state": "failed", "error": str(error)})
            except Exception as error:  # keep the other records going
                _logger.warning("A Lettermint suppression could not be deleted: %s", error)
                record._fail(error)
            else:
                twin = (
                    self.sudo().search(
                        [
                            ("connection_id", "=", record.connection_id.id),
                            ("ref", "=", ref),
                            ("id", "!=", record.id),
                        ]
                    )
                    if ref
                    else self.browse()
                )
                if not ref or twin:
                    # Nothing to delete, or the echo of this suppression is stored already.
                    twin.write({"state": "deleted", "blocked_by_lettermint": False})
                    record.unlink()
                else:
                    record.write({"state": "deleted", "ref": ref, "attempts": 0, "error": False})
            self._commit()
        return len(records) == DELETE_BATCH

    # ------------------------------------------------------------------
    # Import and export
    # ------------------------------------------------------------------

    @api.model
    def _import_page(self, connection):
        """Import one page of Lettermint suppressions. Return True when more pages remain."""
        client = connection._client()
        if not connection.suppression_import_routes:
            routes = client.list(f"/projects/{connection.project_ref}/routes")
            connection.suppression_import_routes = ",".join(route["id"] for route in routes) or "-"
        route_ids = set(connection.suppression_import_routes.split(","))
        params = {"page[size]": 100}
        if connection.suppression_import_cursor:
            params["page[cursor]"] = connection.suppression_import_cursor
        body = client.get("/suppressions", params)
        for item in body.get("data") or []:
            if not isinstance(item, dict):
                continue
            scope = item.get("scope")
            if (
                scope == "team"
                or (scope == "project" and item.get("project_id") == connection.project_ref)
                or (scope == "route" and item.get("route_id") in route_ids)
            ):
                try:
                    with self.env.cr.savepoint():
                        self._from_lettermint(
                            connection,
                            item,
                            message=False,
                            seen_at=connection.suppression_import_started_at,
                        )
                except psycopg2.IntegrityError:
                    # An event stored the same suppression at the same time.
                    continue
        connection.suppression_import_cursor = body.get("next_cursor") or False
        return bool(body.get("next_cursor"))

    @api.model
    def _reconcile_lettermint(self, connection):
        """Handle suppressions that are gone from Lettermint, for example while the
        synchronization was off."""
        started = connection.suppression_import_started_at
        gone = self.sudo().search(
            [
                ("connection_id", "=", connection.id),
                ("state", "=", "synced"),
                ("ref", "!=", False),
                ("create_date", "<", started),
                "|",
                ("seen_at", "=", False),
                ("seen_at", "<", started),
            ]
        )
        for record in gone:
            # The same handling as a suppression.removed event. When someone deleted the
            # suppression of Odoo in Lettermint, Odoo does not create it again.
            self._removed_in_lettermint(connection, {"suppression_id": record.ref})

    @api.model
    def _reconcile_odoo(self, connection):
        """Delete suppressions of Odoo for addresses that are no longer on the blocklist."""
        own = self.sudo().search(
            [
                ("connection_id", "=", connection.id),
                ("origin", "=", "odoo"),
                ("state", "not in", ("delete", "deleted")),
            ]
        )
        active = set(
            self.env["mail.blacklist"]
            .sudo()
            .search([("email", "in", own.mapped("email")), ("active", "=", True)])
            .mapped("email")
        )
        self._blocklist_removed(
            [email for email in own.mapped("email") if email not in active], connections=connection
        )

    @api.model
    def _export_page(self, connection):
        """Send one part of the Odoo blocklist. Return True when more entries remain."""
        last = int(connection.suppression_import_cursor or 0)
        if not last:
            self._reconcile_odoo(connection)
        entries = (
            self.env["mail.blacklist"]
            .sudo()
            .search([("active", "=", True), ("id", ">", last)], order="id", limit=EXPORT_PER_RUN)
        )
        # Blocks that Lettermint caused are not sent back as manual suppressions.
        from_lettermint = set(
            self.sudo()
            .search(
                [
                    ("email", "in", entries.mapped("email")),
                    ("origin", "=", "lettermint"),
                    ("blocked_by_lettermint", "=", True),
                    ("state", "=", "synced"),
                ]
            )
            .mapped("email")
        )
        self._blocklist_added(
            [email for email in entries.mapped("email") if email not in from_lettermint],
            connections=connection,
        )
        connection.suppression_import_cursor = str(entries[-1:].id or last)
        return len(entries) == EXPORT_PER_RUN

    @api.model
    def _import(self):
        """Continue the import of each connection. Return True when work remains."""
        more = False
        now = fields.Datetime.now()
        connections = (
            self.env["lettermint.connection"]
            .sudo()
            .search(
                [
                    ("suppression_import_state", "=", "running"),
                    ("sync_suppressions", "=", True),
                    "|",
                    ("suppression_import_next_at", "=", False),
                    ("suppression_import_next_at", "<=", now),
                ]
            )
        )
        for connection in connections:
            try:
                if connection.suppression_import_phase != "odoo":
                    for _page in range(IMPORT_PAGES_PER_RUN):
                        if not self._import_page(connection):
                            self._reconcile_lettermint(connection)
                            connection.write(
                                {
                                    "suppression_import_phase": "odoo",
                                    "suppression_import_cursor": False,
                                }
                            )
                            break
                        self._commit()
                    else:
                        more = True
                        self._commit()
                        continue
                if self._export_page(connection):
                    more = True
                else:
                    connection.write(
                        {
                            "suppression_import_state": "done",
                            "suppression_import_phase": False,
                            "suppression_import_cursor": False,
                            "suppression_import_routes": False,
                            "suppression_import_error": False,
                        }
                    )
                connection.suppression_import_attempts = 0
            except Exception as error:  # try again later, then report the problem
                if rate_limit(error):
                    connection.suppression_import_next_at = now + RATE_LIMIT_PAUSE
                    self._commit()
                    continue
                _logger.warning("Lettermint suppressions could not be imported: %s", error)
                attempts = connection.suppression_import_attempts + 1
                connection.write(
                    {
                        "suppression_import_attempts": attempts,
                        "suppression_import_state": "failed"
                        if attempts >= MAX_ATTEMPTS
                        else "running",
                        "suppression_import_next_at": now + retry_delay(attempts),
                        "suppression_import_error": str(error)[:2000],
                    }
                )
            self._commit()
        return more

    @api.model
    def _cron_sync(self):
        self._recover_stale()
        more = False
        try:
            more = self._delete() or more
            more = self._push() or more
        except RateLimited:
            self._trigger(fields.Datetime.now() + RATE_LIMIT_PAUSE)
        more = self._import() or more
        self.sudo().search(
            [
                ("state", "=", "deleted"),
                ("write_date", "<", fields.Datetime.now() - timedelta(days=TOMBSTONE_DAYS)),
            ]
        ).unlink()
        if more:
            self._trigger()

    def action_retry(self):
        for record in self.filtered(lambda record: record.state == "failed"):
            active = self._blocklist(record.email).active
            record.write(
                {
                    "state": "push" if active else "delete",
                    "attempts": 0,
                    "next_attempt_at": False,
                    "error": False,
                }
            )
        self._trigger()
        return True
