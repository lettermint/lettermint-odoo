"""Send real email through Lettermint from the local demo database. Roll back all records.

Run with scripts/test-live.sh. The sender, recipient, and project API token must be
supplied for this test. Use a recipient that you control or a sandbox project.
"""

import base64
import os
import threading
from unittest.mock import patch

from odoo import modules
from odoo.addons.lettermint_mail import transport

if env.cr.dbname != "lettermint_demo":
    raise RuntimeError("Use only the local demo database.")
token = os.environ.get("LETTERMINT_LIVE_TOKEN")
sender = os.environ.get("LETTERMINT_LIVE_FROM")
recipient = os.environ.get("LETTERMINT_LIVE_TO")
if not token or not sender or not recipient:
    raise RuntimeError("Set LETTERMINT_LIVE_TOKEN, LETTERMINT_LIVE_FROM, and LETTERMINT_LIVE_TO.")
route = os.environ.get("LETTERMINT_LIVE_ROUTE") or False
broadcast_route = os.environ.get("LETTERMINT_LIVE_BROADCAST_ROUTE") or False
accepted = []
original_send = transport.ApiSession.send_message


def record_send(session, message, from_addr, to_addrs):
    result = original_send(session, message, from_addr, to_addrs)
    accepted.append((str(message["Subject"]), str(message["Message-ID"]), session.last_message_id))
    return result


# Fail instead of keeping the token or test records when Odoo code tries to commit.
commit_guard = patch.object(
    type(env.cr), "commit", side_effect=RuntimeError("The live check must not commit.")
)
commit_guard.start()
try:
    if os.environ.get("LETTERMINT_LIVE_API_URL"):
        env["ir.config_parameter"].set_param(
            "lettermint.api_url", os.environ["LETTERMINT_LIVE_API_URL"]
        )
    domain = sender.rsplit("@", 1)[1]
    env["ir.mail_server"].search([]).write({"sequence": 100})
    server = env["ir.mail_server"].create(
        {
            "name": "Lettermint live check",
            "smtp_authentication": "lettermint",
            "lettermint_token": token,
            "lettermint_consent": True,
            "lettermint_route": route,
            "from_filter": domain,
            "sequence": -100,
        }
    )
    env.company.email = sender
    env["ir.config_parameter"].set_param("mail.default.from", sender.split("@", 1)[0])
    alias_domain = env.company.alias_domain_id
    if alias_domain:
        alias_domain.name = domain
    else:
        env.company.alias_domain_id = env["mail.alias.domain"].create({"name": domain})
    server.test_smtp_connection()
    print("PASS: the project API token is valid")

    with (
        patch.object(transport.ApiSession, "send_message", record_send),
        patch("smtplib.SMTP", side_effect=AssertionError("Unexpected SMTP connection")),
        patch("smtplib.SMTP_SSL", side_effect=AssertionError("Unexpected SMTP connection")),
    ):
        invoice = env["account.move"].search([("ref", "=", "LM-DEMO")], limit=1)
        assert invoice, "Missing demo invoice. Run scripts/setup.sh first."
        env["ir.config_parameter"].set_param("report.url", "http://odoo:8069")
        pdf, _ = env["ir.actions.report"]._render_qweb_pdf(
            "account.account_invoices", res_ids=invoice.ids
        )
        attachment = env["ir.attachment"].create(
            {
                "name": "invoice.pdf",
                "datas": base64.b64encode(pdf),
                "mimetype": "application/pdf",
                "res_model": "account.move",
                "res_id": invoice.id,
            }
        )
        mail = env["mail.mail"].create(
            {
                "subject": "Lettermint live check: invoice",
                "email_from": sender,
                "email_to": recipient,
                "model": "account.move",
                "res_id": invoice.id,
                "body_html": "<p>The invoice PDF is attached.</p>",
                "attachment_ids": [(4, attachment.id)],
                "auto_delete": False,
            }
        )
        mail.send(raise_exception=True)
        assert mail.state == "sent", mail.failure_reason
        print("PASS: an invoice email with a PDF attachment was accepted")

        partner = env["res.partner"].create({"name": "Live check reader", "email": recipient})
        message = invoice.message_post(
            body="Lettermint live check: chatter notification",
            subject="Lettermint live check: chatter",
            partner_ids=partner.ids,
            message_type="comment",
            subtype_xmlid="mail.mt_comment",
        )
        mails = env["mail.mail"].search([("mail_message_id", "=", message.id)])
        mails.send(raise_exception=True)
        notification = message.notification_ids.filtered(lambda n: n.res_partner_id == partner)
        assert notification.notification_status == "sent", notification.failure_reason
        print("PASS: a chatter notification was accepted")

        user = (
            env["res.users"]
            .with_context(no_reset_password=True)
            .create({"name": "Live check user", "login": recipient, "email": recipient})
        )
        before = len(accepted)
        last_mail_id = env["mail.mail"].search([], order="id desc", limit=1).id
        user.action_reset_password()
        # Send only the reset email if Odoo queued it. Leave other queued email alone.
        env["mail.mail"].search([("id", ">", last_mail_id), ("state", "=", "outgoing")]).send(
            raise_exception=True
        )
        assert len(accepted) > before, "No password reset email was sent"
        print("PASS: a password reset email was accepted")

        if broadcast_route:
            campaign_server = server.copy(
                {
                    "name": "Lettermint live check campaigns",
                    "lettermint_token": token,
                    "lettermint_consent": True,
                    "lettermint_route": broadcast_route,
                    "sequence": 200,
                }
            )
            mailing_list = env["mailing.list"].create({"name": "Live check list"})
            env["mailing.contact"].create(
                {
                    "name": "Live check reader",
                    "email": recipient,
                    "list_ids": [(4, mailing_list.id)],
                }
            )
            mailing = env["mailing.mailing"].create(
                {
                    "subject": "Lettermint live check: campaign",
                    "email_from": sender,
                    "mailing_model_id": env.ref("mass_mailing.model_mailing_list").id,
                    "contact_list_ids": [(4, mailing_list.id)],
                    "mail_server_id": campaign_server.id,
                    "body_html": "<p>Campaign check</p>",
                }
            )
            # Odoo commits after each campaign batch outside tests. Queue the email without a
            # commit, then send it below in this transaction.
            thread = threading.current_thread()
            with (
                patch.object(type(env["mail.mail"]), "send", return_value=True),
                patch.object(modules.module, "current_test", True),
                patch.object(thread, "testing", True, create=True),
            ):
                mailing.action_send_mail()
            queued = env["mail.mail"].search([("mailing_id", "=", mailing.id)])
            assert queued, "The campaign created no email"
            queued.send(raise_exception=True)
            assert set(mailing.mailing_trace_ids.mapped("trace_status")) == {"sent"}
            print("PASS: a campaign email was accepted on the broadcast route")
finally:
    commit_guard.stop()
    env.cr.rollback()

for subject, rfc_message_id, lettermint_id in accepted:
    print(f"ACCEPTED: {lettermint_id} {rfc_message_id} {subject}")
