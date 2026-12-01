from odoo.exceptions import UserError
from odoo.modules.neutralize import get_neutralization_queries
from odoo.tests import Form, TransactionCase, tagged

from ..hooks import uninstall_hook
from ..models.lettermint_connection import TEAM_TOKEN_ABILITIES, WEBHOOK_EVENTS
from ..team_api import TeamApiError
from .common import OTHER_PROJECT, PROJECT, SETUP_TOKEN, FakeLettermint


@tagged("post_install", "-at_install")
class TestSetup(TransactionCase):
    def setUp(self):
        super().setUp()
        self.api = FakeLettermint()
        patcher = self.api.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.env["ir.config_parameter"].sudo().set_param("web.base.url", "https://odoo.example.com")

    def option(self, setup, kind, ref):
        return setup.option_ids.filtered(lambda option: option.kind == kind and option.ref == ref)

    def loaded(self, token=SETUP_TOKEN):
        setup = self.env["lettermint.setup"].create({"setup_token": token})
        setup.action_load()
        return setup

    def connect(self, **values):
        setup = self.loaded()
        setup.write(
            dict(
                {
                    "project_option_id": self.option(setup, "project", PROJECT).id,
                    "route_option_id": self.option(setup, "route", "r1").id,
                    "domain_option_id": self.option(setup, "domain", "d1").id,
                    "consent": True,
                },
                **values,
            )
        )
        return setup, setup.action_connect()

    def test_load_options(self):
        setup = self.loaded()
        self.assertEqual(setup.step, "project")
        self.assertFalse(setup.error_message)
        projects = setup.option_ids.filtered(lambda option: option.kind == "project")
        self.assertEqual(sorted(projects.mapped("ref")), sorted([PROJECT, OTHER_PROJECT]))
        routes = setup.option_ids.filtered(lambda option: option.kind == "route")
        self.assertNotIn("inbound", routes.mapped("slug"))
        self.assertEqual(
            sorted(setup.option_ids.filtered(lambda o: o.kind == "domain").mapped("name")),
            ["example.com", "limited.example.com"],
        )

    def test_load_error_removes_token(self):
        self.api.fail[("GET", "/projects")] = TeamApiError("Lettermint returned HTTP 401.", 401)
        setup = self.loaded()
        self.assertFalse(setup.setup_token_value)
        self.assertEqual(setup.step, "token")
        self.assertIn("401", setup.error_message)

    def test_connect_creates_tokens_servers_and_webhook(self):
        setup, action = self.connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        self.assertFalse(setup.setup_token_value)
        self.assertEqual(connection.project_ref, PROJECT)
        self.assertEqual(connection.name, "Shop")

        team_token = next(t for t in self.api.tokens.values() if t["path"] == "/team/api-tokens")
        self.assertEqual(team_token["abilities"], TEAM_TOKEN_ABILITIES)
        self.assertEqual(team_token["name"], "Odoo " + self.env.cr.dbname)
        self.assertTrue(connection.team_token.startswith("lm_team_"))
        self.assertNotEqual(connection.team_token, SETUP_TOKEN)

        transactional = connection.mail_server_ids.filtered(
            lambda server: server.lettermint_route == "outgoing"
        )
        self.assertEqual(transactional.smtp_authentication, "lettermint")
        self.assertEqual(transactional.from_filter, "example.com")
        self.assertTrue(transactional.lettermint_token.startswith("lm_project_"))
        self.assertTrue(transactional.lettermint_consent)
        other = self.env["ir.mail_server"].search(
            [("id", "not in", connection.mail_server_ids.ids)]
        )
        self.assertTrue(all(transactional.sequence < server.sequence for server in other))

        webhook = self.api.webhooks[connection.webhook_ref]
        self.assertEqual(webhook["url"], connection.webhook_url)
        self.assertTrue(webhook["url"].startswith("https://odoo.example.com/lettermint/webhook/"))
        self.assertEqual(webhook["scope"], "project")
        self.assertEqual(webhook["project_ids"], [PROJECT])
        self.assertTrue(set(WEBHOOK_EVENTS) <= set(webhook["events"]))
        self.assertEqual(connection.webhook_secret, "whsec_" + connection.webhook_ref)
        # The test event is sent after the commit, when Odoo can find the webhook.
        self.assertNotIn(f"/webhooks/{connection.webhook_ref}/test", self.api.paths("POST"))
        self.env.cr.postcommit.run()
        self.assertIn(f"/webhooks/{connection.webhook_ref}/test", self.api.paths("POST"))
        self.assertTrue(
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("base_setup.default_external_email_server")
        )
        # Setup creates the tokens with the token of the administrator. Later calls use the
        # stored team token.
        token_calls = [call for call in self.api.calls if call[1].endswith("/api-tokens")]
        self.assertEqual({call[3] for call in token_calls}, {SETUP_TOKEN})

    def test_http_base_url_skips_webhook(self):
        self.env["ir.config_parameter"].sudo().set_param("web.base.url", "http://localhost:8069")
        _setup, action = self.connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        self.assertFalse(connection.webhook_ref)
        self.assertFalse(self.api.webhooks)
        self.assertIn("No webhook", connection.status_message)
        with self.assertRaises(UserError):
            connection.action_create_webhook()

    def test_failure_removes_created_resources(self):
        self.api.fail[("POST", "/webhooks")] = TeamApiError("Lettermint returned HTTP 422.", 422)
        setup, action = self.connect()
        self.assertEqual(action["res_model"], "lettermint.setup")
        self.assertIn("422", setup.error_message)
        self.assertFalse(setup.setup_token_value)
        self.assertEqual(setup.step, "token")
        self.assertFalse(self.api.tokens)
        self.assertFalse(self.env["lettermint.connection"].search([]))
        self.assertFalse(
            self.env["ir.mail_server"].search([("lettermint_token", "like", "lm_project_")])
        )
        # Entering the token again keeps the selections.
        setup.write({"setup_token": SETUP_TOKEN})
        setup.action_load()
        self.assertEqual(setup.project_option_id.ref, PROJECT)
        self.assertEqual(setup.domain_option_id.ref, "d1")

    def test_domain_limited_to_other_project(self):
        setup = self.loaded()
        setup.write(
            {
                "project_option_id": self.option(setup, "project", PROJECT).id,
                "route_option_id": self.option(setup, "route", "r1").id,
                "domain_option_id": self.option(setup, "domain", "d2").id,
                "consent": True,
            }
        )
        setup.action_connect()
        self.assertIn("limited", setup.error_message)
        self.assertFalse(self.api.tokens)

    def test_token_is_not_sent_back(self):
        setup = self.loaded()
        self.assertEqual(setup.setup_token_value, SETUP_TOKEN)
        self.assertFalse(setup.read(["setup_token"])[0]["setup_token"])

    def test_validation_error_removes_token(self):
        setup = self.loaded()
        setup.write(
            {
                "project_option_id": self.option(setup, "project", PROJECT).id,
                "route_option_id": self.option(setup, "route", "r1").id,
                "domain_option_id": self.option(setup, "domain", "d1").id,
            }
        )
        action = setup.action_connect()
        self.assertEqual(action["res_model"], "lettermint.setup")
        self.assertIn("allow the transfer", setup.error_message)
        self.assertFalse(setup.setup_token_value)
        self.assertFalse(self.api.tokens)

    def test_project_is_connected_once(self):
        self.connect()
        setup, action = self.connect()
        self.assertEqual(action["res_model"], "lettermint.setup")
        self.assertIn("already connected", setup.error_message)
        self.assertFalse(setup.setup_token_value)
        self.assertEqual(len(self.env["lettermint.connection"].search([])), 1)

    def test_unused_tokens_are_removed(self):
        setup = self.loaded()
        disconnect = self.env["lettermint.disconnect"].create(
            {
                "connection_id": self.env["lettermint.connection"]
                .create({"name": "Other", "project_ref": OTHER_PROJECT})
                .id,
                "setup_token": SETUP_TOKEN,
            }
        )
        recent = self.loaded()
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE lettermint_setup SET write_date = now() - interval '1 hour' WHERE id = %s",
            [setup.id],
        )
        self.env.cr.execute(
            "UPDATE lettermint_disconnect SET write_date = now() - interval '1 hour' WHERE id = %s",
            [disconnect.id],
        )
        self.env.invalidate_all()
        self.env["lettermint.setup"]._cron_remove_unused_tokens()
        self.assertFalse(setup.setup_token_value)
        self.assertFalse(disconnect.setup_token_value)
        self.assertEqual(recent.setup_token_value, SETUP_TOKEN)

    def test_rollback_removes_created_resources(self):
        self.connect()
        self.assertEqual(len(self.api.tokens), 2)
        self.assertEqual(len(self.api.webhooks), 1)
        # Odoo runs this when the transaction is rolled back after the wizard returned.
        self.env.cr.postrollback.run()
        self.assertFalse(self.api.tokens)
        self.assertFalse(self.api.webhooks)

    def test_webhook_without_secret_is_removed(self):
        self.api.webhook_secret = False
        setup, _action = self.connect()
        self.assertIn("invalid webhook", setup.error_message)
        self.assertFalse(self.api.webhooks)
        self.assertFalse(self.api.tokens)

    def test_disconnect_with_setup_token(self):
        _setup, action = self.connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        servers = connection.mail_server_ids
        self.env["lettermint.disconnect"].create(
            {"connection_id": connection.id, "setup_token": SETUP_TOKEN}
        ).action_disconnect()
        self.assertFalse(connection.exists())
        self.assertFalse(self.api.webhooks)
        self.assertFalse(self.api.tokens)
        self.assertFalse(any(servers.mapped("active")))
        self.assertFalse(any(servers.mapped("lettermint_token")))

    def test_disconnect_without_setup_token(self):
        _setup, action = self.connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        team_token = connection.team_token
        result = (
            self.env["lettermint.disconnect"]
            .create({"connection_id": connection.id})
            .action_disconnect()
        )
        self.assertFalse(self.api.webhooks)
        self.assertEqual(len(self.api.tokens), 2)
        delete = next(call for call in self.api.calls if call[0] == "DELETE")
        self.assertEqual(delete[3], team_token)
        self.assertEqual(result["params"]["type"], "info")

    def test_disconnect_refused_while_a_template_uses_the_server(self):
        _setup, action = self.connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        server = connection.mail_server_ids[:1]
        self.env["mail.template"].create(
            {
                "name": "Uses Lettermint",
                "model_id": self.env.ref("base.model_res_partner").id,
                "mail_server_id": server.id,
            }
        )
        wizard = self.env["lettermint.disconnect"].create(
            {"connection_id": connection.id, "setup_token": SETUP_TOKEN}
        )
        calls = len(self.api.calls)
        result = wizard.action_disconnect()
        self.assertEqual(result["params"]["type"], "danger")
        self.assertIn("Uses Lettermint", result["params"]["message"])
        self.assertEqual(len(self.api.calls), calls)
        self.assertTrue(connection.exists())
        self.assertTrue(server.active and server.lettermint_token)
        self.assertFalse(wizard.setup_token_value)

    def test_check_and_update_webhook(self):
        _setup, action = self.connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        self.assertIn("The webhook is ready", connection.status_message)
        self.api.deliveries = [{"id": "x", "status": "client_error", "http_status_code": 404}]
        connection.action_check()
        self.assertIn("HTTP 404", connection.status_message)
        self.assertNotIn("The webhook is ready", connection.status_message)
        self.api.deliveries = [{"id": "y", "status": "success", "http_status_code": 200}]
        self.env["ir.config_parameter"].sudo().set_param("web.base.url", "https://new.example.com")
        connection.invalidate_recordset(["webhook_url"])
        connection.action_check()
        self.assertIn("Update Webhook", connection.status_message)
        connection.action_update_webhook()
        self.assertTrue(
            self.api.webhooks[connection.webhook_ref]["url"].startswith("https://new.example.com/")
        )
        self.assertIn("The webhook is ready", connection.status_message)

    def test_uninstall_deletes_webhooks(self):
        _setup, action = self.connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        uninstall_hook(self.env)
        self.assertNotIn(connection.webhook_ref, self.api.webhooks)
        delete = next(call for call in self.api.calls if call[0] == "DELETE")
        self.assertEqual(delete[3], connection.team_token)

    def test_neutralize_removes_credentials(self):
        setup = self.loaded()
        _setup, action = self.connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        servers = connection.mail_server_ids
        self.env.flush_all()
        for query in get_neutralization_queries(["lettermint_mail"]):
            self.env.cr.execute(query)
        self.env.invalidate_all()
        self.assertFalse(connection.active)
        self.assertFalse(connection.team_token)
        self.assertFalse(connection.webhook_secret)
        self.assertFalse(any(servers.mapped("lettermint_token")))
        self.assertFalse(setup.exists())

    def test_settings_open_setup(self):
        action = self.env["res.config.settings"].create({}).action_lettermint_setup()
        self.assertEqual(action["res_model"], "lettermint.setup")


@tagged("post_install", "-at_install")
class TestViews(TransactionCase):
    """Open the forms as an administrator, like the web client does."""

    def test_forms_open(self):
        admin = self.env.ref("base.user_admin")
        for model in (
            "lettermint.setup",
            "lettermint.disconnect",
            "lettermint.connection",
            "lettermint.event",
            "res.config.settings",
            "ir.mail_server",
            "res.partner",
        ):
            with self.subTest(model=model):
                views = (
                    self.env[model].with_user(admin).get_views([(False, "form"), (False, "list")])
                )
                self.assertIn("form", views["views"])
        setup = Form(self.env["lettermint.setup"].with_user(admin))
        setup.setup_token = SETUP_TOKEN
        record = setup.save()
        self.assertEqual(record.sudo().setup_token_value, SETUP_TOKEN)
        self.assertFalse(record.with_user(admin).read(["setup_token"])[0]["setup_token"])
