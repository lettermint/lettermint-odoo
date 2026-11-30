# Official Lettermint connector for Odoo

[![Tests](https://img.shields.io/github/actions/workflow/status/lettermint/lettermint-odoo/test.yml?branch=19.0&label=tests&style=flat-square)](https://github.com/lettermint/lettermint-odoo/actions/workflows/test.yml)
[![License](https://img.shields.io/badge/license-LGPL--3.0-blue?style=flat-square)](LICENSE)
[![Join our Discord server](https://img.shields.io/discord/1305510095588819035?logo=discord&logoColor=eee&label=Discord&labelColor=464ce5&color=0D0E28&cacheSeconds=43200)](https://lettermint.co/r/discord)

Send email with [Lettermint](https://lettermint.co) from Odoo. Send invoices, notifications, and email campaigns with your Lettermint project.

This connector is in **beta** for Odoo Community 18 and 19. Live email delivery still needs verification. Odoo Enterprise and Odoo.sh have not been verified.

## Features

- Send business email through Lettermint.
- Connect Odoo to a Lettermint project with a guided setup.
- Select a Lettermint route for each outgoing mail server.
- Send campaigns with Odoo tracking and unsubscribe links.
- See bounces and failed deliveries on Odoo messages, contacts, and campaign statistics.
- Keep the Odoo blocklist and the Lettermint suppressions in sync.
- Receive replies and alias email in Odoo without an incoming mail server.
- Test your connection and send a test email from Odoo.

## Requirements

- Odoo Community 18 or 19, with access to install server add-ons.
- A [Lettermint account](https://lettermint.co) and a verified sender domain.
- For the guided setup, a team API token with full access. Odoo does not keep this token.
- To receive delivery events, Odoo must be available at a public HTTPS address. If one Odoo server has more than one database, the server must select the database from the host name, for example with `dbfilter`.

For Odoo Online, use the separate [SMTP setup guide](docs/odoo-online.md). These add-ons cannot be installed on Odoo Online.

## Installation

1. Download the branch for your Odoo version: [18.0](https://github.com/lettermint/lettermint-odoo/archive/refs/heads/18.0.zip) or [19.0](https://github.com/lettermint/lettermint-odoo/archive/refs/heads/19.0.zip).
2. Extract the archive. Copy the `lettermint_mail` folder into your Odoo add-ons directory. For campaigns, also copy `lettermint_mass_mailing`. For incoming email, also copy `lettermint_mail_inbound`.
3. Restart Odoo and enable developer mode.
4. Open **Apps → Update Apps List**.
5. Install **Lettermint Email**. For campaigns, also install **Lettermint Email Marketing** and Odoo **Email Marketing**. For incoming email, also install **Lettermint Incoming Email**.

## Configuration

### Guided setup

1. In Lettermint, create a project and verify your sender domain.
2. In Lettermint, open **Team settings → API tokens** and create a team API token with full access and no expiry date.
3. In Odoo, open **Settings**. In the **Emails** section, select **Set up Lettermint**.
4. Enter the team API token and select **Next**.
5. Select the project, the route for business email, and the sender domain. If **Lettermint Email Marketing** is installed, also select the route for campaigns.
6. Read the data transfer notice, select **Allow email data transfer**, and select **Connect**.

Odoo then creates these items:

- A project API token and a team API token named `Odoo <database>`. The team API token can only read projects, routes, domains, and messages, and manage webhooks and suppressions.
- An outgoing mail server for each selected route. The server for business email gets the highest priority. The campaign server becomes the default server for new campaigns.
- A webhook for delivery events, if Odoo uses a public HTTPS address. Lettermint sends a test event to it.

Odoo does not keep the team API token that you entered. You can delete it in Lettermint after the setup.

Open the connection from **Settings → Lettermint connections**. Select **Check Connection** to check the project and the webhook. If the web base URL of Odoo changes, select **Update Webhook**. To stop, select **Disconnect**. Odoo archives the servers of the connection and deletes the webhook. Enter a team API token in the disconnect window if Odoo must also delete its API tokens in Lettermint.

### Manual setup

1. In Lettermint, create a project, verify your sender domain, and create a project API token.
2. In Odoo, open **Settings → Technical → Email → Outgoing Mail Servers** in developer mode.
3. Create a server. Select **Lettermint API** under **Authenticate with**.
4. Set **FROM Filtering** to your verified sender address or domain. Set the server priority. A smaller number has higher priority.
5. Enter your project API token. A team API token cannot be used to send email.
6. Enter a route slug, or leave it empty to use the project's default outbound route.
7. Read the data transfer notice, select **Allow email data transfer**, and save.
8. Select **Test Connection** to check your credentials.
9. Select **Send Test Email** and use an address that you control. Check the inbox and your Lettermint activity.

A successful connection test does not confirm that the sender or route is ready. Send a test email before you use the server for business email.

### Email campaigns

The guided setup creates the server for campaigns. For a manual setup, create an outgoing mail server with the Lettermint route for your campaigns. Select this server in the campaign's **Settings → Mail Server** field. If the field is hidden, enable the dedicated outgoing mail server option in Email Marketing settings.

Keep **Use Exclusion List** enabled where this setting is available. Send a test campaign and check its tracking and unsubscribe links before you send it to your contacts.

## Usage notes

- Each email must have at least one visible **To** recipient. Use SMTP for emails with BCC recipients only.
- The limit is 50 recipients per email and 25 MB per request, including attachments.
- Use SMTP for signed or encrypted emails and other message formats that the API does not support.
- To receive replies, use **Lettermint Incoming Email** or configure an incoming mail server in Odoo.
- To inspect a failed email, open **Settings → Technical → Email → Emails**. Correct the cause before you try again. If the send result is unclear, or the attempt is more than 24 hours old, check Lettermint activity first to avoid duplicate email.

## Delivery results

With a webhook, Lettermint reports what happens after Odoo sends an email through a Lettermint API server. Email that Odoo sends through SMTP does not get these results. Odoo updates the same statuses that it uses for its own bounce handling:

| Lettermint event | Result in Odoo |
| --- | --- |
| Hard bounce | The recipient status on the message becomes **Bounced**. The bounce counter of the contact increases. In a campaign, the recipient becomes **Bounced**. With Email Marketing, Odoo adds an address to the blocklist after repeated bounces. |
| Failed delivery | The recipient status becomes **Exception** with the reason. In a campaign, the recipient becomes **Exception**. |
| Suppressed recipient | The recipient status becomes **Exception**. In a campaign, the recipient becomes **Cancelled** with the reason **Blacklisted Address**. |
| Rejected by content policy | All recipients of the rejected email get the status **Exception**. |

Odoo shows an email as **Delivered** when Lettermint accepts it. A later bounce or failure replaces that status. Other events, such as soft bounces, opens, and clicks, do not change a status. Administrators can see all events under **Settings → Technical → Email → Lettermint Events**, and on the contact with the **Email events** button.

Odoo processes an event about one minute after it arrives. If an event cannot be processed, Odoo tries again later. After five attempts, the event gets the status **Failed**. Open the event to see the error, and select **Process Again** after you correct the cause.

## Suppressions and the blocklist

The guided setup keeps the Odoo blocklist and the suppressions of the Lettermint project in sync. The Odoo blocklist applies to email campaigns.

- **Lettermint to Odoo.** When Lettermint suppresses an address for the project or for the whole team, Odoo adds it to the blocklist. This includes hard bounces, spam complaints, unsubscribes, and manual suppressions. When Lettermint removes the suppression, Odoo removes the address from the blocklist again, but only if the suppression put it there. Suppressions of a domain or an extension are not copied.
- **Odoo to Lettermint.** When an address is added to the Odoo blocklist, for example from an unsubscribe link, Odoo adds a manual suppression for campaign email to the project. When the address is removed from the blocklist, Odoo deletes this suppression. Odoo does not delete suppressions that Lettermint created, such as bounces and complaints. Remove those in Lettermint.

After the setup, Odoo imports the existing suppressions and then sends the existing blocklist to Lettermint. A large list can take some minutes. To import again, open the connection and select **Import Suppressions**. To stop the synchronization, turn off **Synchronize suppressions** on the connection. Each change is listed under **Settings → Technical → Email → Lettermint Suppressions**. If Lettermint refuses a change five times, it gets the status **Failed**. Correct the cause and select **Try Again**.

## Incoming email

With **Lettermint Incoming Email**, Lettermint receives email for the Odoo alias domain and sends it to Odoo. Odoo adds replies to the correct document and creates records from email to aliases, such as leads, tasks, or applicants, in the same way as with an incoming mail server.

The domain must use Lettermint for incoming email. All email for the domain then goes to Odoo. Use a domain that only Odoo uses, for example `replies.example.com`. Do not use the domain of your mailboxes.

1. Complete the guided setup. Incoming email needs the webhook, so Odoo must use a public HTTPS address.
2. Open the connection from **Settings → Lettermint connections** and select **Set Up Incoming Email**.
3. Enter the domain. Keep **Use as Odoo alias domain** and **Move existing aliases** selected, so that Odoo sends replies and alias email to this domain. Notifications keep a sender address on your sending domain, because Lettermint sends only from verified domains.
4. Confirm the MX record, enter a team API token with full access, and select **Set Up**. Odoo creates an inbound route in the project and adds incoming email to the webhook. Odoo does not keep the token.
5. With your DNS provider, add an MX record for the domain with priority `10` and the value `lettermint.mx`.
6. Select **Check Connection**. Lettermint checks the MX record regularly. When the connection shows that incoming email is ready, send a reply to an Odoo email and check that it appears on the document.

Odoo processes only email for its own inbound route. Other inbound routes of the project are ignored. Lettermint holds email above the spam threshold of the route until you release it in Lettermint. Lettermint refuses email larger than 25 MB, and Odoo shows the refusal as an event. To stop incoming email, disconnect with a team API token. Odoo then deletes the inbound route and gives the company and its aliases the previous alias domain again. Without a token, delete the route in Lettermint. If you uninstall only **Lettermint Incoming Email**, Odoo restores the alias domain and removes the incoming email events from the webhook, but the route stays in Lettermint.

## Data transfer

After administrator consent, the connector sends sender and recipient addresses, message content, headers, and attachments to Lettermint for delivery. Each email also includes the Odoo database ID and the email Message-ID as metadata. Lettermint returns this metadata in delivery events. A Lettermint account is required. Service fees can apply. See the [Lettermint privacy policy](https://lettermint.co/privacy-policy).

## Support

For help, join our [Discord server](https://lettermint.co/r/discord) or email [help@lettermint.co](mailto:help@lettermint.co).

- [Lettermint documentation](https://lettermint.co/docs)
- [Report an issue](https://github.com/lettermint/lettermint-odoo/issues)

## License

This connector is available under the [LGPL-3.0 license](LICENSE).
