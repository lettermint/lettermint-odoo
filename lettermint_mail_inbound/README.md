# Lettermint Incoming Email for Odoo

Receive replies and alias email in Odoo through [Lettermint](https://lettermint.co). No incoming mail server is necessary.

This module is in **beta** for Odoo Community 18 and 19. Odoo Enterprise and Odoo.sh have not been verified. It requires **Lettermint Email** with a guided setup and a webhook.

## Installation

Copy the module into your Odoo add-ons directory, restart Odoo, and update the Apps list in developer mode. Install **Lettermint Incoming Email**.

## Configuration

Open the Lettermint connection and select **Set Up Incoming Email**. Enter a domain that only Odoo uses, for example `replies.example.com`, and keep **Use as Odoo alias domain** selected. Enter a team API token with full access. Odoo creates an inbound route and does not keep the token. Add an MX record for the domain with priority `10` and the value `lettermint.mx`.

See the [configuration guide](https://github.com/lettermint/lettermint-odoo#incoming-email) for full instructions.

## Usage notes

- All email for the domain goes to Odoo. Do not use the domain of your mailboxes.
- Odoo processes only email for its own inbound route.
- Lettermint holds email above the spam threshold until you release it in Lettermint.

## Support

Join our [Discord server](https://lettermint.co/r/discord) or email [help@lettermint.co](mailto:help@lettermint.co).

## License

This module is available under the [LGPL-3.0 license](LICENSE).
