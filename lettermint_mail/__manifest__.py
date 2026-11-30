{
    "name": "Lettermint Email",
    "version": "19.0.0.1.0",
    "summary": "Send Odoo email through Lettermint",
    "description": "Requires a Lettermint account. Service fees can apply. After "
    "administrator consent, this module sends sender and recipient "
    "addresses, message content, headers, and attachments to "
    "Lettermint for email delivery. Lettermint reports bounces and "
    "failed deliveries back to Odoo.",
    "author": "Lettermint",
    "website": "https://lettermint.co",
    "license": "LGPL-3",
    "category": "Marketing/Email Marketing",
    "depends": ["mail"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/ir.model.access.csv",
        "data/ir_cron.xml",
        "views/ir_mail_server_views.xml",
        "views/lettermint_views.xml",
        "wizard/setup_views.xml",
        "wizard/test_email_views.xml",
    ],
    "installable": True,
    "application": True,
    "price": 0.0,
    "currency": "EUR",
    "uninstall_hook": "uninstall_hook",
    "images": ["static/description/banner.png"],
    "support": "help@lettermint.co",
}
