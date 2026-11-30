"""Run the Lettermint setup and disconnect against a real Lettermint team. Roll back all records.

Run with scripts/test-live-setup.sh. The script creates API tokens and a webhook in the
team, sends one email through the new server, and deletes the webhook and tokens again.
"""

import os
from unittest.mock import patch

if env.cr.dbname != "lettermint_demo":
    raise RuntimeError("Use only the local demo database.")
setup_token = os.environ.get("LETTERMINT_LIVE_SETUP_TOKEN")
project_ref = os.environ.get("LETTERMINT_LIVE_PROJECT")
sender = os.environ.get("LETTERMINT_LIVE_FROM")
recipient = os.environ.get("LETTERMINT_LIVE_TO")
if not setup_token or not project_ref or not sender or not recipient:
    raise RuntimeError(
        "Set LETTERMINT_LIVE_SETUP_TOKEN, LETTERMINT_LIVE_PROJECT, LETTERMINT_LIVE_FROM, "
        "and LETTERMINT_LIVE_TO."
    )
commit_guard = patch.object(
    type(env.cr), "commit", side_effect=RuntimeError("The live check must not commit.")
)
commit_guard.start()
connection = env["lettermint.connection"]
try:
    if os.environ.get("LETTERMINT_LIVE_API_URL"):
        env["ir.config_parameter"].set_param(
            "lettermint.api_url", os.environ["LETTERMINT_LIVE_API_URL"]
        )
    # Lettermint accepts only a public HTTPS webhook address. Deliveries to this address
    # can fail; the check only needs Lettermint to accept the webhook.
    env["ir.config_parameter"].set_param(
        "web.base.url", os.environ.get("LETTERMINT_LIVE_BASE_URL") or "https://example.com"
    )
    env["ir.mail_server"].search([]).write({"sequence": 100})
    setup = env["lettermint.setup"].create({"setup_token": setup_token})
    setup.action_load()
    assert not setup.error_message, setup.error_message
    project = setup.option_ids.filtered(lambda o: o.kind == "project" and o.ref == project_ref)
    assert project, "The project is not in the team."
    setup.project_option_id = project
    setup._onchange_project_option_id()
    domain = sender.rsplit("@", 1)[1]
    setup.domain_option_id = setup.option_ids.filtered(
        lambda o: o.kind == "domain" and o.name == domain
    )
    assert setup.domain_option_id, f"{domain} is not a verified domain of the team."
    setup.consent = True
    action = setup.action_connect()
    assert not setup.error_message, setup.error_message
    connection = env["lettermint.connection"].browse(action["res_id"])
    assert not setup.setup_token_value
    assert connection.team_token and connection.webhook_ref and connection.webhook_secret
    print("PASS: setup created the tokens, servers, and webhook:", connection.status_message)

    server = connection.mail_server_ids.filtered(
        lambda s: s.lettermint_route == setup.route_option_id.slug
    )
    env.company.email = sender
    mail = env["mail.mail"].create(
        {
            "subject": "Lettermint live check: guided setup",
            "email_from": sender,
            "email_to": recipient,
            "body_html": "<p>Sent with the server that the setup created.</p>",
            "mail_server_id": server.id,
            "auto_delete": False,
        }
    )
    mail.send(raise_exception=True)
    assert mail.state == "sent", mail.failure_reason
    print("PASS: the new server sent an email")

    connection.action_test_webhook()
    connection.action_check()
    print("CHECK:", connection.status_message.replace("\n", " "))
    if os.environ.get("LETTERMINT_LIVE_BASE_URL"):
        # Only a reachable Odoo address can receive the events.
        assert "The webhook is ready" in connection.status_message, connection.status_message
        print("PASS: the connection check reports a ready webhook")
finally:
    try:
        if connection:
            result = (
                env["lettermint.disconnect"]
                .create({"connection_id": connection.id, "setup_token": setup_token})
                .action_disconnect()
            )
            assert result["params"]["type"] == "success", result["params"]["message"]
            print("PASS: disconnect deleted the webhook and the API tokens")
    finally:
        commit_guard.stop()
        env.cr.rollback()
