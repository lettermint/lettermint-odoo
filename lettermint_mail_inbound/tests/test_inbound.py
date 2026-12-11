import base64
import email
import email.policy
from unittest.mock import MagicMock, patch

from odoo.tests import Form, TransactionCase, tagged

from odoo.addons.lettermint_mail.team_api import TeamApiError
from odoo.addons.lettermint_mail.tests.common import PROJECT, SETUP_TOKEN, FakeLettermint

from ..inbound import (
    InboundError,
    add_delivered_to,
    allowed_download,
    build_message,
    message_bytes,
)

ROUTE = "odoo-incoming-email"


def inbound_data(**values):
    return dict(
        {
            "route": ROUTE,
            "message_id": "lm-inbound-1",
            "from": {"email": "customer@example.com", "name": "Customer", "subaddress": None},
            "to": [{"email": "catchall@replies.example.com", "name": None, "subaddress": None}],
            "cc": [],
            "recipient": "catchall@replies.example.com",
            "reply_to": None,
            "subject": "Re: Your order",
            "date": "2026-11-30T12:00:00.000Z",
            "body": {"text": "Thank you, received.", "html": "<p>Thank you, received.</p>"},
            "headers": [{"name": "Message-ID", "value": "<reply-1@example.com>"}],
            "attachments": [],
        },
        **values,
    )


@tagged("post_install", "-at_install")
class TestInboundMessage(TransactionCase):
    def test_build_message(self):
        data = inbound_data(
            cc=[{"email": "copy@example.com", "name": "Copy"}],
            headers=[
                {"name": "Message-ID", "value": "<reply-1@example.com>"},
                {"name": "In-Reply-To", "value": "<original@example.com>"},
                {"name": "References", "value": "<original@example.com>"},
                {"name": "Content-Type", "value": "text/plain"},
                {"name": "X-Multi", "value": "first\nsecond"},
                {"name": "Received", "value": ["from a", "from b"]},
            ],
            attachments=[
                {
                    "filename": "receipt.pdf",
                    "content_type": "application/pdf",
                    "size": 4,
                    "content_id": None,
                    "content": base64.b64encode(b"%PDF").decode(),
                },
                {
                    "filename": "logo.png",
                    "content_type": "image/png",
                    "size": 3,
                    "content_id": "logo@example.com",
                    "content": base64.b64encode(b"PNG").decode(),
                },
            ],
        )
        message = email.message_from_bytes(build_message(data), policy=email.policy.SMTP)
        self.assertEqual(message["Message-ID"], "<reply-1@example.com>")
        self.assertEqual(message["In-Reply-To"], "<original@example.com>")
        self.assertEqual(message["From"], "Customer <customer@example.com>")
        self.assertEqual(message["Cc"], "Copy <copy@example.com>")
        self.assertEqual(message["X-Multi"], "first second")
        self.assertEqual(message.get_all("Received"), ["from a", "from b"])
        self.assertEqual(message.get_body(("plain",)).get_content().strip(), "Thank you, received.")
        self.assertIn("<p>Thank you", message.get_body(("html",)).get_content())
        attachments = {part.get_filename(): part for part in message.iter_attachments()}
        self.assertEqual(attachments["receipt.pdf"].get_content(), b"%PDF")
        self.assertEqual(attachments["logo.png"]["Content-ID"], "<logo@example.com>")

    def test_invalid_attachment(self):
        data = inbound_data(attachments=[{"filename": "x", "content": "not base64!"}])
        with self.assertRaises(InboundError):
            build_message(data)

    def test_delivered_to(self):
        raw = b"From: a@example.com\r\nTo: b@example.com\r\n\r\nBody\r\nDelivered-To: x\r\n"
        result = add_delivered_to(raw, "alias@replies.example.com")
        self.assertTrue(result.startswith(b"Delivered-To: alias@replies.example.com\r\n"))
        self.assertEqual(add_delivered_to(result, "alias@replies.example.com"), result)
        other = add_delivered_to(
            b"Delivered-To: other@example.com\r\n" + raw, "alias@replies.example.com"
        )
        self.assertIn(b"Delivered-To: alias@replies.example.com", other)
        self.assertEqual(add_delivered_to(raw, None), raw)

    def test_raw_download(self):
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [b"From: a@example.com\r\n", b"\r\nBody"]
        data = inbound_data(raw={"url": "https://storage.lettermint.co/raw/1?signature=x"})
        with patch(
            "odoo.addons.lettermint_mail_inbound.inbound.requests.get", return_value=response
        ) as get:
            raw = message_bytes(data)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertTrue(raw.startswith(b"Delivered-To: catchall@replies.example.com\r\n"))
        self.assertTrue(raw.endswith(b"\r\nBody"))
        response.status_code = 403
        with patch(
            "odoo.addons.lettermint_mail_inbound.inbound.requests.get", return_value=response
        ):
            with self.assertRaises(InboundError):
                message_bytes(data)
        for url in (
            "http://storage.lettermint.co/raw/1",
            "https://storage.example.com/raw/1",
            "https://lettermint.co.example.com/raw/1",
            # urlsplit sees lettermint.co, but requests connects to attacker.example.
            "https://attacker.example\\@lettermint.co/x",
            "https://attacker.example\\.lettermint.co/x",
            "https://user@storage.lettermint.co/raw/1",
            "https://user:secret@storage.lettermint.co/raw/1",
            "https://storage.lettermint.co@attacker.example/raw/1",
            "https://attacker.example#@storage.lettermint.co/raw/1",
            "https://storage.lettermint.co\t/raw/1",
            "//storage.lettermint.co/raw/1",
            "http://localhost/raw/1",
            "https://127.0.0.1/raw/1",
            "http://[::1]/raw/1",
            "http://host.docker.internal/raw/1",
        ):
            with self.subTest(url=url), patch(
                "odoo.addons.lettermint_mail_inbound.inbound.requests.get"
            ) as get:
                with self.assertRaises(InboundError):
                    message_bytes(inbound_data(raw={"url": url}))
                get.assert_not_called()

    def test_local_download_needs_local_api(self):
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [b"From: a@example.com\r\n\r\nBody"]
        for url in ("http://localhost/raw/1", "http://[::1]/raw/1", "http://host.docker.internal/raw/1"):
            self.assertFalse(allowed_download(url))
            self.assertTrue(allowed_download(url, allow_local=True))
            with self.subTest(url=url), patch(
                "odoo.addons.lettermint_mail_inbound.inbound.requests.get", return_value=response
            ):
                raw = message_bytes(inbound_data(raw={"url": url}), allow_local=True)
            self.assertTrue(raw.endswith(b"Body"))
        # A local instance does not make other hosts or tricks acceptable.
        self.assertFalse(allowed_download("http://storage.lettermint.co/raw/1", allow_local=True))
        self.assertFalse(allowed_download("http://attacker.example\\@localhost/x", allow_local=True))

    def test_unusual_content(self):
        forwarded = b"From: a@example.com\r\nSubject: Original\r\n\r\nOriginal body\r\n"
        data = inbound_data(
            **{"from": {"email": "jos\u00e9@ex\u00e4mple.com", "name": "Jos\u00e9"}},
            headers=[
                {"name": "Message-ID", "value": "<one@example.com>"},
                {"name": "Message-ID", "value": "<two@example.com>"},
            ],
            attachments=[
                {
                    "filename": "original.eml",
                    "content_type": "message/rfc822",
                    "content": base64.b64encode(forwarded).decode(),
                },
                {
                    "filename": "invite.ics",
                    "content_type": "text/calendar; method=REQUEST; charset=UTF-8",
                    "content": base64.b64encode(b"BEGIN:VCALENDAR").decode(),
                },
            ],
        )
        message = email.message_from_bytes(build_message(data), policy=email.policy.SMTP)
        self.assertEqual(message["Message-ID"], "<one@example.com>")
        self.assertIn("ex\u00e4mple.com", str(message["From"]))
        attachments = {part.get_filename(): part for part in message.iter_attachments()}
        self.assertEqual(attachments["original.eml"].get_content()["Subject"], "Original")
        self.assertEqual(attachments["invite.ics"].get_param("method"), "REQUEST")


@tagged("post_install", "-at_install")
class TestInboundProcessing(TransactionCase):
    def setUp(self):
        super().setUp()
        trigger = patch.object(type(self.env["ir.cron"]), "_trigger")
        trigger.start()
        self.addCleanup(trigger.stop)
        self.connection = self.env["lettermint.connection"].create(
            {
                "name": "Shop",
                "project_ref": PROJECT,
                "webhook_secret": "whsec_test",
                "inbound_route_ref": "route-1",
                "inbound_route_slug": ROUTE,
                "inbound_domain": "replies.example.com",
            }
        )
        self.record = self.env["res.partner"].create({"name": "Order"})
        self.original = self.record.message_post(body="Your order", message_type="comment")
        self.counter = 0

    def event(self, data, event_type="message.inbound"):
        self.counter += 1
        envelope = {
            "id": f"in-{self.counter}",
            "event": event_type,
            "timestamp": "2026-11-30T12:00:00Z",
            "data": data,
        }
        event = self.env["lettermint.event"]._store(self.connection, envelope)
        event.next_attempt_at = False
        self.env["lettermint.event"]._cron_process_events()
        return event

    def reply_data(self):
        return inbound_data(
            headers=[
                {"name": "Message-ID", "value": "<reply-1@example.com>"},
                {"name": "In-Reply-To", "value": self.original.message_id},
                {"name": "References", "value": self.original.message_id},
            ]
        )

    def test_reply_reaches_the_document(self):
        event = self.event(self.reply_data())
        self.assertEqual(event.state, "done", event.error)
        reply = self.env["mail.message"].search([("message_id", "=", "<reply-1@example.com>")])
        self.assertEqual((reply.model, reply.res_id), ("res.partner", self.record.id))
        self.assertIn("Thank you, received.", reply.body)
        self.assertEqual(event.summary, "From customer@example.com: Re: Your order")
        # The content and links are removed after processing.
        self.assertNotIn("body", event.payload)
        self.assertEqual(event.payload["route"], ROUTE)
        # A repeated message is not added twice.
        self.event(self.reply_data())
        self.assertEqual(
            self.env["mail.message"].search_count([("message_id", "=", "<reply-1@example.com>")]), 1
        )

    def test_other_route_is_ignored(self):
        event = self.event(inbound_data(route="support-inbox"))
        self.assertEqual(event.state, "ignored")
        # Odoo does not keep the content of email for other applications.
        self.assertNotIn("body", event.payload)
        self.assertNotIn("attachments", event.payload)

    def test_route_from_context(self):
        # Lettermint can report the route as "inbound". The context names the route.
        data = self.reply_data()
        data["route"] = "inbound"
        self.counter += 1
        envelope = {
            "id": "ctx-1",
            "event": "message.inbound",
            "context": {"scope": "route", "route_id": "route-1"},
            "data": data,
        }
        event = self.env["lettermint.event"]._store(self.connection, envelope)
        event.next_attempt_at = False
        self.env["lettermint.event"]._cron_process_events()
        self.assertEqual(event.state, "done")

    def test_raw_message_is_processed(self):
        data = self.reply_data()
        raw = build_message(data)
        data = dict(data, raw={"url": "https://storage.lettermint.co/raw/1"}, body={"text": "x"})
        with patch("odoo.addons.lettermint_mail_inbound.inbound.download", return_value=raw):
            event = self.event(data)
        self.assertEqual(event.state, "done", event.error)
        self.assertTrue(
            self.env["mail.message"].search([("message_id", "=", "<reply-1@example.com>")])
        )

    def test_local_downloads_only_for_local_api(self):
        Event = self.env["lettermint.event"]
        parameters = self.env["ir.config_parameter"].sudo()
        for value, expected in (
            (False, False),
            ("https://api.lettermint.co/v1", False),
            ("https://localhost.example.com/v1", False),
            ("http://host.docker.internal/v1", True),
            ("http://localhost:8000/v1", True),
        ):
            parameters.set_param("lettermint.api_url", value)
            with self.subTest(value=value):
                self.assertEqual(Event._local_lettermint(), expected)

    def test_other_errors_are_retried(self):
        with patch.object(
            type(self.env["mail.thread"]), "message_process", side_effect=ValueError("broken")
        ):
            event = self.event(self.reply_data())
        self.assertEqual((event.state, event.attempts), ("pending", 1))
        self.assertIn("body", event.payload)

    def test_message_without_route_is_ignored(self):
        event = self.event(
            inbound_data(
                to=[{"email": "nobody@nowhere.example"}], recipient="nobody@nowhere.example"
            )
        )
        self.assertEqual(event.state, "ignored")
        self.assertIn("Not delivered in Odoo", event.summary)

    def test_download_problem_is_retried(self):
        data = self.reply_data()
        data["raw"] = {"url": "https://storage.example.com/raw/1"}
        with patch(
            "odoo.addons.lettermint_mail_inbound.inbound.download",
            side_effect=InboundError("Cannot download the message from Lettermint."),
        ):
            event = self.event(data)
        self.assertEqual((event.state, event.attempts), ("pending", 1))
        self.assertIn("Cannot download", event.error)

    def test_rejected_event_is_kept(self):
        event = self.event(
            {
                "rejection_id": "r1",
                "route": ROUTE,
                "reason": "message_too_large",
                "smtp": {"code": 552, "message": "Message too large"},
                "recipients": ["catchall@replies.example.com"],
            },
            event_type="inbound.rejected",
        )
        self.assertEqual(event.state, "done")
        self.assertEqual(event.summary, "message_too_large 552 Message too large")


@tagged("post_install", "-at_install")
class TestInboundSetup(TransactionCase):
    def setUp(self):
        super().setUp()
        self.api = FakeLettermint()
        patcher = self.api.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.env["ir.config_parameter"].sudo().set_param("web.base.url", "https://odoo.example.com")
        setup = self.env["lettermint.setup"].create({"setup_token": SETUP_TOKEN})
        setup.action_load()
        setup.write(
            {
                "project_option_id": setup.option_ids.filtered(lambda o: o.ref == PROJECT).id,
                "domain_option_id": setup.option_ids.filtered(lambda o: o.ref == "d1").id,
                "consent": True,
            }
        )
        setup._onchange_project_option_id()
        self.connection = self.env["lettermint.connection"].browse(setup.action_connect()["res_id"])
        AliasDomain = self.env["mail.alias.domain"]
        self.previous_alias_domain = self.env.company.alias_domain_id or AliasDomain.create(
            {"name": "old.example.net"}
        )
        self.env.company.alias_domain_id = self.previous_alias_domain
        self.alias = self.env["mail.alias"].create(
            {
                "alias_name": "lettermint-test",
                "alias_model_id": self.env.ref("base.model_res_partner").id,
                "alias_domain_id": self.previous_alias_domain.id,
            }
        )

    def wizard(self, **values):
        return self.env["lettermint.inbound.setup"].create(
            dict(
                {
                    "connection_id": self.connection.id,
                    "domain": "Replies.Example.com",
                    "confirm_mx": True,
                    "setup_token": SETUP_TOKEN,
                },
                **values,
            )
        )

    def test_events_without_inbound(self):
        self.assertNotIn("message.inbound", self.connection._webhook_events())

    def test_default_domain_and_refused_domains(self):
        wizard = (
            self.env["lettermint.inbound.setup"]
            .with_context(default_connection_id=self.connection.id)
            .create({})
        )
        self.assertEqual(wizard.domain, "replies.example.com")
        wizard = self.wizard(domain="example.com")
        wizard.action_setup()
        self.assertIn("separate domain", wizard.error_message)
        self.assertFalse(self.api.created_routes)

    def test_setup(self):
        wizard = self.wizard()
        action = wizard.action_setup()
        self.assertEqual(action["res_model"], "lettermint.connection", wizard.error_message)
        route = self.api.created_routes[self.connection.inbound_route_ref]
        self.assertEqual(route["inbound_domain"], "replies.example.com")
        self.assertEqual(route["route_type"], "inbound")
        self.assertEqual(self.connection.inbound_route_slug, ROUTE)
        self.assertFalse(self.connection.inbound_verified)
        webhook = self.api.webhooks[self.connection.webhook_ref]
        self.assertIn("message.inbound", webhook["events"])
        self.assertIn("inbound.rejected", webhook["events"])
        alias_domain = self.env.company.alias_domain_id
        self.assertEqual(alias_domain.name, "replies.example.com")
        # Notifications keep a sender address on the verified sending domain.
        self.assertTrue(alias_domain.default_from_email.endswith("@example.com"))
        self.assertEqual(self.alias.alias_domain_id, alias_domain)
        self.assertFalse(wizard.setup_token_value)
        self.assertIn("does not point to lettermint.mx", self.connection.status_message)

        self.api.mx_ok = True
        self.api.created_routes[self.connection.inbound_route_ref]["inbound_domain_verified_at"] = (
            "2026-11-30T13:00:00Z"
        )
        self.connection.action_check()
        self.assertTrue(self.connection.inbound_verified)
        self.assertIn("is ready", self.connection.status_message)

        self.env["lettermint.disconnect"].create(
            {"connection_id": self.connection.id, "setup_token": SETUP_TOKEN}
        ).action_disconnect()
        self.assertFalse(self.api.created_routes)
        self.assertEqual(self.env.company.alias_domain_id, self.previous_alias_domain)
        self.assertEqual(self.alias.alias_domain_id, self.previous_alias_domain)

    def test_uninstall_undoes_the_setup(self):
        self.wizard().action_setup()
        self.connection._uninstall_inbound()
        self.assertEqual(self.env.company.alias_domain_id, self.previous_alias_domain)
        webhook = self.api.webhooks[self.connection.webhook_ref]
        self.assertNotIn("message.inbound", webhook["events"])

    def test_checks(self):
        for values, text in (
            ({"confirm_mx": False}, "MX record"),
            ({"domain": "abc.lettermint.app"}, "Lettermint domains"),
            ({"domain": "not a domain"}, "domain name"),
        ):
            with self.subTest(values=values):
                wizard = self.wizard(**values)
                wizard.action_setup()
                self.assertIn(text, wizard.error_message)
                self.assertFalse(wizard.setup_token_value)
        self.assertFalse(self.api.created_routes)

    def test_webhook_is_required(self):
        self.connection.webhook_ref = False
        wizard = self.wizard()
        wizard.action_setup()
        self.assertIn("needs the webhook", wizard.error_message)
        self.assertFalse(self.api.created_routes)

    def test_failure_removes_the_route(self):
        self.api.fail[("PUT", f"/webhooks/{self.connection.webhook_ref}")] = TeamApiError(
            "Lettermint returned HTTP 422.", 422
        )
        alias_domain = self.env.company.alias_domain_id
        wizard = self.wizard()
        wizard.action_setup()
        self.assertIn("422", wizard.error_message)
        self.assertFalse(self.api.created_routes)
        self.assertFalse(self.connection.inbound_route_ref)
        self.assertEqual(self.env.company.alias_domain_id, alias_domain)

    def test_unused_tokens_are_removed(self):
        wizard = self.wizard()
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE lettermint_inbound_setup SET write_date = now() - interval '1 hour' WHERE id = %s",
            [wizard.id],
        )
        self.env.invalidate_all()
        self.env["lettermint.setup"]._cron_remove_unused_tokens()
        self.assertFalse(wizard.setup_token_value)

    def test_wizard_opens(self):
        admin = self.env.ref("base.user_admin")
        views = self.env["lettermint.inbound.setup"].with_user(admin).get_views([(False, "form")])
        self.assertIn("form", views["views"])
        wizard = Form(
            self.env["lettermint.inbound.setup"]
            .with_user(admin)
            .with_context(default_connection_id=self.connection.id)
        )
        self.assertEqual(wizard.domain, "replies.example.com")
        connection = self.env["lettermint.connection"].with_user(admin)
        self.assertIn("form", connection.get_views([(False, "form")])["views"])
