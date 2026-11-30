from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from ..team_api import TeamApiError
from .common import OTHER_PROJECT, PROJECT, FakeLettermint

TEAM_TOKEN = "lm_team_stored"
PROJECT_CONTEXT = {"scope": "project", "team_id": "t", "project_id": PROJECT, "route_id": None}
TEAM_CONTEXT = {"scope": "team", "team_id": "t", "project_id": None, "route_id": None}


@tagged("post_install", "-at_install")
class TestSuppressionSync(TransactionCase):
    def setUp(self):
        super().setUp()
        self.api = FakeLettermint()
        patcher = self.api.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        trigger = patch.object(type(self.env["ir.cron"]), "_trigger")
        self.trigger = trigger.start()
        self.addCleanup(trigger.stop)
        self.connection = self.env["lettermint.connection"].create(
            {
                "name": "Shop",
                "project_ref": PROJECT,
                "team_token": TEAM_TOKEN,
                "webhook_secret": "whsec_test",
            }
        )
        self.Blocklist = self.env["mail.blacklist"]
        self.Suppression = self.env["lettermint.suppression"]
        self.counter = 0

    def event(
        self,
        event_type,
        suppression_id,
        email="Reader@Example.com",
        reason="hard_bounce",
        applies_to="all",
        context=TEAM_CONTEXT,
    ):
        self.counter += 1
        envelope = {
            "id": f"evt-{self.counter}",
            "event": event_type,
            "timestamp": "2026-11-30T12:00:00Z",
            "context": context,
            "data": {
                "suppression_id": suppression_id,
                "type": "email",
                "value": email,
                "reason": reason,
                "applies_to": applies_to,
            },
        }
        event = self.env["lettermint.event"]._store(self.connection, envelope)
        event.next_attempt_at = False
        self.env["lettermint.event"]._cron_process_events()
        return event

    def echo(self, email="reader@example.com"):
        """Send the suppression.added event of the suppression that Odoo created."""
        suppression_id = next(
            key for key, item in self.api.suppressions.items() if item["value"] == email
        )
        self.event(
            "suppression.added",
            suppression_id,
            email=email,
            reason="manual",
            applies_to="broadcast",
            context=PROJECT_CONTEXT,
        )
        return suppression_id

    def blocked(self, email="reader@example.com"):
        return self.Blocklist.with_context(active_test=False).search([("email", "=", email)]).active

    def records(self, **domain):
        return self.Suppression.search([(key, "=", value) for key, value in domain.items()])

    def sync(self):
        self.Suppression._cron_sync()

    def test_lettermint_suppression_blocks_and_unblocks(self):
        event = self.event("suppression.added", "s1")
        self.assertEqual(event.state, "done")
        self.assertTrue(self.blocked())
        record = self.records(ref="s1")
        self.assertEqual((record.origin, record.blocked_by_lettermint), ("lettermint", True))
        self.sync()
        self.assertNotIn("/suppressions", self.api.paths("POST"))

        self.event("suppression.removed", "s1")
        self.assertFalse(self.blocked())
        self.assertEqual(record.state, "deleted")
        self.sync()
        self.assertFalse(self.api.paths("DELETE"))
        # A repeated addition of the removed suppression changes nothing.
        self.event("suppression.added", "s1")
        self.assertFalse(self.blocked())

    def test_removal_before_addition(self):
        self.assertEqual(self.event("suppression.removed", "s1").state, "ignored")
        self.event("suppression.added", "s1")
        self.assertFalse(self.blocked())

    def test_odoo_block_is_not_given_to_a_bounce(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        own = self.records(origin="odoo")
        self.assertEqual((own.state, own.posted, own.ref), ("synced", True, False))
        # A bounce suppression arrives before the echo of the Odoo suppression.
        self.event("suppression.added", "bounce-1")
        self.assertFalse(own.ref)
        bounce = self.records(ref="bounce-1")
        self.assertEqual((bounce.origin, bounce.blocked_by_lettermint), ("lettermint", False))
        own_id = self.echo()
        self.assertEqual(own.ref, own_id)
        # The bounce is removed in Lettermint. The address stays blocked.
        self.event("suppression.removed", "bounce-1")
        self.assertTrue(self.blocked())
        # Unblocking in Odoo deletes only the suppression that Odoo created.
        self.Blocklist._remove("reader@example.com")
        self.sync()
        self.assertEqual(
            [call[1] for call in self.api.calls if call[0] == "DELETE"], [f"/suppressions/{own_id}"]
        )

    def test_odoo_blocklist_is_pushed_and_removed(self):
        self.Blocklist._add("Reader@Example.com")
        record = self.records(origin="odoo")
        self.assertEqual(record.state, "push")
        self.sync()
        self.assertEqual((record.state, record.posted), ("synced", True))
        payload = next(call[2] for call in self.api.calls if call[:2] == ("POST", "/suppressions"))
        self.assertEqual(
            payload,
            {
                "emails": ["reader@example.com"],
                "reason": "manual",
                "scope": "project",
                "project_id": PROJECT,
                "applies_to": "broadcast",
            },
        )
        self.assertEqual(
            next(call[3] for call in self.api.calls if call[1] == "/suppressions"), TEAM_TOKEN
        )
        suppression_id = self.echo()
        self.assertEqual(record.ref, suppression_id)
        self.assertEqual(len(self.Suppression.search([])), 1)

        self.Blocklist._remove("reader@example.com")
        self.assertEqual(record.state, "delete")
        self.sync()
        self.assertEqual(record.state, "deleted")
        self.assertFalse(self.api.suppressions)
        # The event of the removal changes nothing more.
        self.event("suppression.removed", suppression_id, reason="manual", applies_to="broadcast")
        self.assertFalse(self.blocked())

    def test_removal_without_known_id_looks_it_up(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.Blocklist._remove("reader@example.com")
        self.sync()
        self.assertFalse(self.api.suppressions)

    def test_lookup_does_not_guess(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        # A person created another manual broadcast suppression for the address.
        self.api.suppressions["by-person"] = dict(
            next(iter(self.api.suppressions.values())), id="by-person"
        )
        self.Blocklist._remove("reader@example.com")
        self.sync()
        record = self.records(origin="odoo")
        self.assertEqual(record.state, "failed")
        self.assertIn("More than one", record.error)
        self.assertEqual(len(self.api.suppressions), 2)

    def test_lookup_ignores_other_suppressions(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.api.suppressions.update(
            {
                "for-all": dict(
                    next(iter(self.api.suppressions.values())), id="for-all", applies_to="all"
                ),
            }
        )
        self.Blocklist._remove("reader@example.com")
        self.sync()
        self.assertEqual(list(self.api.suppressions), ["for-all"])

    def test_quick_add_and_remove_sends_nothing(self):
        self.Blocklist._add("reader@example.com")
        self.Blocklist._remove("reader@example.com")
        self.sync()
        self.assertFalse(self.api.calls)
        self.assertFalse(self.Suppression.search([]))

    def test_repeated_block_and_unblock_without_webhook(self):
        for _round in range(2):
            self.Blocklist._add("reader@example.com")
            self.sync()
            self.Blocklist._remove("reader@example.com")
        self.sync()
        self.assertFalse(self.api.suppressions)

    def test_unblock_during_the_request(self):
        self.Blocklist._add("reader@example.com")
        original = self.api.request

        def request(client, method, path, payload=None, params=None):
            result = original(client, method, path, payload, params)
            if (method, path) == ("POST", "/suppressions"):
                # The contact resubscribes while Lettermint creates the suppression.
                self.Blocklist._remove("reader@example.com")
            return result

        with patch.object(self.api, "request", request):
            self.sync()
        record = self.records(origin="odoo")
        self.assertEqual((record.state, record.posted), ("delete", True))
        self.sync()
        self.assertFalse(self.api.suppressions)
        self.assertFalse(self.blocked())

    def test_unblock_waits_for_the_last_lettermint_suppression(self):
        self.event("suppression.added", "hard-bounce")
        self.event("suppression.added", "unsubscribe", reason="unsubscribe")
        self.assertFalse(self.records(ref="unsubscribe").blocked_by_lettermint)
        self.event("suppression.removed", "hard-bounce")
        self.assertTrue(self.blocked())
        self.assertTrue(self.records(ref="unsubscribe").blocked_by_lettermint)
        self.event("suppression.removed", "unsubscribe")
        self.assertFalse(self.blocked())

    def test_odoo_unblock_keeps_lettermint_suppression(self):
        self.event("suppression.added", "s1")
        self.Blocklist._remove("reader@example.com")
        self.sync()
        self.assertFalse(self.api.paths("DELETE"))
        self.assertFalse(self.records(ref="s1").blocked_by_lettermint)
        # The administrator blocks the address again. A later removal in Lettermint keeps it.
        self.Blocklist._add("reader@example.com")
        self.event("suppression.removed", "s1")
        self.assertTrue(self.blocked())

    def test_existing_suppression_is_not_taken_over(self):
        self.api.existing.add("reader@example.com")
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.assertFalse(self.Suppression.search([]))
        self.Blocklist._remove("reader@example.com")
        self.sync()
        self.assertFalse(self.api.paths("DELETE"))

    def test_refused_addresses(self):
        self.Blocklist._add("a..b@example.com")
        self.Blocklist._add("refused@example.com")
        self.Blocklist._add("good@example.com")
        self.api.refuse.add("refused@example.com")
        self.sync()
        self.assertEqual(self.records(email="a..b@example.com").state, "failed")
        self.assertEqual(self.records(email="refused@example.com").state, "failed")
        self.assertIn("422", self.records(email="refused@example.com").error)
        self.assertEqual(self.records(email="good@example.com").state, "synced")
        self.assertEqual(
            [item["value"] for item in self.api.suppressions.values()], ["good@example.com"]
        )

    def test_rate_limit_pauses_without_attempts(self):
        self.Blocklist._add("reader@example.com")
        self.api.fail[("POST", "/suppressions")] = TeamApiError(
            "Lettermint returned HTTP 429.", 429
        )
        self.trigger.reset_mock()
        self.sync()
        record = self.records(origin="odoo")
        self.assertEqual((record.state, record.attempts), ("push", 0))
        self.assertTrue(any(call.args and call.args[0] for call in self.trigger.call_args_list))

    def test_unknown_result_is_retried_and_kept(self):
        self.Blocklist._add("reader@example.com")
        record = self.records(origin="odoo")
        self.api.fail[("POST", "/suppressions")] = TeamApiError(
            "Lettermint returned HTTP 500.", 500
        )
        for attempt in range(1, 6):
            record.next_attempt_at = False
            self.sync()
            self.assertEqual(record.attempts, attempt)
        self.assertEqual((record.state, record.posted), ("failed", True))
        del self.api.fail[("POST", "/suppressions")]
        record.action_retry()
        self.sync()
        self.assertEqual(record.state, "synced")

    def test_sync_can_be_disabled(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.connection.sync_suppressions = False
        self.assertEqual(
            self.event("suppression.added", "s1", email="other@example.com").state, "ignored"
        )
        self.assertFalse(self.blocked("other@example.com"))
        self.Blocklist._remove("reader@example.com")
        self.Blocklist._add("new@example.com")
        self.sync()
        self.assertEqual(self.records(origin="odoo").state, "synced")
        self.assertFalse(self.records(email="new@example.com"))
        self.assertFalse(self.api.paths("DELETE"))
        # Turning the synchronization on imports again.
        self.connection.sync_suppressions = True
        self.assertEqual(self.connection.suppression_import_state, "running")

    def test_domain_suppression_is_ignored(self):
        envelope = {
            "id": "evt-domain",
            "event": "suppression.added",
            "data": {"suppression_id": "s9", "type": "domain", "value": "example.com"},
        }
        event = self.env["lettermint.event"]._store(self.connection, envelope)
        event.next_attempt_at = False
        self.env["lettermint.event"]._cron_process_events()
        self.assertEqual(event.state, "ignored")

    def test_changed_address(self):
        entry = self.Blocklist._add("old@example.com")
        self.sync()
        entry.email = "new@example.com"
        self.assertEqual(self.records(email="old@example.com").state, "delete")
        self.assertEqual(self.records(email="new@example.com").state, "push")

    def test_import(self):
        self.Blocklist._add("odoo-only@example.com")
        self.Suppression.search([]).unlink()
        items = {
            "team": {"scope": "team", "project_id": None, "route_id": None},
            "project": {"scope": "project", "project_id": PROJECT, "route_id": None},
            "other-project": {"scope": "project", "project_id": OTHER_PROJECT, "route_id": None},
            "route": {"scope": "route", "project_id": None, "route_id": "r2"},
            "other-route": {"scope": "route", "project_id": None, "route_id": "r4"},
        }
        for name, scope in items.items():
            self.api.suppressions[name] = dict(
                scope,
                id=name,
                type="email",
                value=f"{name}@example.com",
                reason="hard_bounce",
                applies_to="all",
            )
        self.api.suppressions["domain"] = dict(
            items["team"], id="domain", type="domain", value="example.org", reason="manual"
        )
        self.connection.action_import_suppressions()
        self.sync()
        self.sync()
        self.assertEqual(self.connection.suppression_import_state, "done")
        for name in ("team", "project", "route"):
            self.assertTrue(self.blocked(f"{name}@example.com"), name)
        for name in ("other-project", "other-route"):
            self.assertFalse(self.blocked(f"{name}@example.com"), name)
        pushed = [
            email
            for call in self.api.calls
            if call[:2] == ("POST", "/suppressions")
            for email in call[2]["emails"]
        ]
        # The Odoo blocklist goes to Lettermint. Blocks that Lettermint caused do not.
        self.assertEqual(pushed, ["odoo-only@example.com"])

    def test_import_failure_is_retried_then_reported(self):
        self.api.fail[("GET", "/suppressions")] = TeamApiError("Lettermint returned HTTP 503.", 503)
        self.connection.action_import_suppressions()
        self.sync()
        self.assertEqual(self.connection.suppression_import_state, "running")
        self.assertEqual(self.connection.suppression_import_attempts, 1)
        for _attempt in range(4):
            self.connection.suppression_import_next_at = False
            self.sync()
        self.assertEqual(self.connection.suppression_import_state, "failed")
        self.assertIn("503", self.connection.suppression_import_error)

    # Scenarios of the second review.

    def test_odoo_unblock_while_sync_was_off(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        own_id = self.echo()
        self.connection.sync_suppressions = False
        self.Blocklist._remove("reader@example.com")
        self.connection.sync_suppressions = True
        self.sync()
        self.sync()
        self.assertEqual(self.connection.suppression_import_state, "done")
        self.assertNotIn(own_id, self.api.suppressions)

    def test_lettermint_removal_while_sync_was_off(self):
        self.api.suppressions["bounce"] = {
            "id": "bounce",
            "type": "email",
            "value": "reader@example.com",
            "reason": "hard_bounce",
            "scope": "team",
            "project_id": None,
            "route_id": None,
            "applies_to": "all",
        }
        self.event("suppression.added", "bounce")
        self.assertTrue(self.blocked())
        # The suppression is older than the next import.
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE lettermint_suppression SET create_date = create_date - interval '1 hour'"
        )
        self.env.invalidate_all()
        self.connection.sync_suppressions = False
        del self.api.suppressions["bounce"]
        self.connection.sync_suppressions = True
        self.sync()
        self.sync()
        self.assertFalse(self.blocked())

    def test_rate_limit_during_isolation_keeps_records_unsent(self):
        for email in ("bad@example.com", "one@example.com", "two@example.com"):
            self.Blocklist._add(email)
        self.api.refuse.add("bad@example.com")
        original = self.api.request
        singles = []

        def request(client, method, path, payload=None, params=None):
            if (method, path) == ("POST", "/suppressions") and len(payload["emails"]) == 1:
                singles.append(payload["emails"][0])
                if len(singles) == 2:
                    raise TeamApiError("Lettermint returned HTTP 429.", 429)
            return original(client, method, path, payload, params)

        with patch.object(self.api, "request", request):
            self.sync()
        # The refused address is checked alone first, then the next request is rate limited.
        self.assertEqual(singles, ["bad@example.com", "one@example.com"])
        self.assertEqual(self.records(email="bad@example.com").state, "failed")
        for email in ("one@example.com", "two@example.com"):
            record = self.records(email=email)
            self.assertEqual((record.state, record.posted, record.attempts), ("push", False, 0))
        self.sync()
        self.assertEqual(self.records(email="two@example.com").state, "synced")

    def test_route_suppression_does_not_stop_the_push(self):
        self.event(
            "suppression.added", "route-1", context={"scope": "route", "project_id": PROJECT}
        )
        self.Blocklist._remove("reader@example.com")
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.assertEqual(self.records(origin="odoo").state, "synced")

    def test_pending_delete_is_cancelled_next_to_a_lettermint_suppression(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        own_id = self.echo()
        self.event("suppression.added", "bounce-1")
        self.Blocklist._remove("reader@example.com")
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.assertIn(own_id, self.api.suppressions)
        self.assertEqual(self.records(origin="odoo").state, "synced")

    def test_odoo_block_is_kept_in_lettermint_after_a_bounce_ends(self):
        self.event("suppression.added", "bounce-1")
        self.Blocklist._remove("reader@example.com")
        # The administrator blocks the address again. The bounce covers it in Lettermint.
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.assertFalse(self.api.paths("POST"))
        self.event("suppression.removed", "bounce-1")
        self.assertTrue(self.blocked())
        self.sync()
        self.assertEqual(
            [item["value"] for item in self.api.suppressions.values()], ["reader@example.com"]
        )

    def test_rate_limit_on_lookup(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.Blocklist._remove("reader@example.com")
        self.api.fail[("GET", "/suppressions")] = TeamApiError("Lettermint returned HTTP 429.", 429)
        self.sync()
        record = self.records(origin="odoo")
        self.assertEqual((record.state, record.attempts), ("delete", 0))

    def test_echo_during_the_request_is_claimed(self):
        self.Blocklist._add("reader@example.com")
        record = self.records(origin="odoo")
        record.write({"state": "posting"})
        self.api.suppressions["s1"] = {
            "id": "s1",
            "type": "email",
            "value": "reader@example.com",
            "reason": "manual",
            "scope": "project",
            "project_id": PROJECT,
            "applies_to": "broadcast",
        }
        self.echo()
        self.assertEqual(record.ref, "s1")
        self.assertFalse(self.records(origin="lettermint"))

    def test_lookup_ignores_older_suppressions(self):
        self.Blocklist._add("reader@example.com")
        self.sync()
        self.api.existing.add("reader@example.com")
        suppression = next(iter(self.api.suppressions.values()))
        suppression["created_at"] = "2020-01-01T00:00:00+00:00"
        self.Blocklist._remove("reader@example.com")
        self.sync()
        self.assertEqual(len(self.api.suppressions), 1)
        self.assertFalse(self.records(origin="odoo"))

    def test_disabled_connection_does_not_hold_a_block(self):
        other = self.env["lettermint.connection"].create(
            {"name": "Other", "project_ref": OTHER_PROJECT, "team_token": TEAM_TOKEN}
        )
        self.Suppression.create(
            {
                "connection_id": other.id,
                "email": "reader@example.com",
                "ref": "other-1",
                "origin": "lettermint",
            }
        )
        other.sync_suppressions = False
        self.event("suppression.added", "s1")
        self.event("suppression.removed", "s1")
        self.assertFalse(self.blocked())

    def test_views_open(self):
        admin = self.env.ref("base.user_admin")
        views = self.Suppression.with_user(admin).get_views([(False, "form"), (False, "list")])
        self.assertIn("form", views["views"])
