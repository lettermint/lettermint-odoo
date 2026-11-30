from odoo.tests import TransactionCase, tagged

from odoo.addons.lettermint_mail.tests.common import PROJECT, SETUP_TOKEN, FakeLettermint


@tagged("post_install", "-at_install")
class TestCampaignSetup(TransactionCase):
    def setUp(self):
        super().setUp()
        self.api = FakeLettermint()
        patcher = self.api.patch()
        patcher.start()
        self.addCleanup(patcher.stop)
        self.env["ir.config_parameter"].sudo().set_param("web.base.url", "https://odoo.example.com")

    def test_campaign_server_is_the_default(self):
        setup = self.env["lettermint.setup"].create({"setup_token": SETUP_TOKEN})
        setup.action_load()
        self.assertTrue(setup.show_campaigns)
        project = setup.option_ids.filtered(lambda o: o.kind == "project" and o.ref == PROJECT)
        setup.project_option_id = project
        setup._onchange_project_option_id()
        self.assertEqual(setup.route_option_id.slug, "outgoing")
        self.assertEqual(setup.broadcast_option_id.slug, "broadcast")
        setup.write(
            {
                "domain_option_id": setup.option_ids.filtered(lambda o: o.ref == "d1").id,
                "consent": True,
            }
        )
        action = setup.action_connect()
        connection = self.env["lettermint.connection"].browse(action["res_id"])
        campaign_server = connection.mail_server_ids.filtered(
            lambda server: server.lettermint_route == "broadcast"
        )
        business_server = connection.mail_server_ids - campaign_server
        self.assertGreater(campaign_server.sequence, business_server.sequence)
        parameters = self.env["ir.config_parameter"].sudo()
        self.assertEqual(
            parameters.get_param("mass_mailing.mail_server_id"), str(campaign_server.id)
        )
        self.assertTrue(parameters.get_param("mass_mailing.outgoing_mail_server"))
        self.assertEqual(
            self.env["mailing.mailing"]._get_default_mail_server_id(), campaign_server.id
        )

        self.env["lettermint.disconnect"].create(
            {"connection_id": connection.id}
        ).action_disconnect()
        self.assertFalse(connection.exists())
        self.assertFalse(campaign_server.active)
        self.assertFalse(parameters.get_param("mass_mailing.mail_server_id"))
