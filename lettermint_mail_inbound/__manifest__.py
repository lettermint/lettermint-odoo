{
    "name": "Lettermint Incoming Email",
    "version": "19.0.0.1.0",
    "summary": "Receive replies and alias email in Odoo through Lettermint",
    "description": "Requires a Lettermint account and Lettermint Email. Service fees can "
    "apply. Lettermint receives email for the Odoo alias domain and sends it to Odoo "
    "with a signed webhook.",
    "author": "Lettermint",
    "website": "https://lettermint.co",
    "license": "LGPL-3",
    "category": "Productivity/Discuss",
    "depends": ["lettermint_mail"],
    "external_dependencies": {"python": ["requests"]},
    "data": [
        "security/ir.model.access.csv",
        "views/lettermint_views.xml",
        "wizard/inbound_setup_views.xml",
    ],
    "installable": True,
    "uninstall_hook": "uninstall_hook",
    "application": False,
    "price": 0.0,
    "currency": "EUR",
    "images": ["static/description/banner.png"],
    "support": "help@lettermint.co",
}
