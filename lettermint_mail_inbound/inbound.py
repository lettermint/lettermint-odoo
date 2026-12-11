"""Turn a Lettermint message.inbound event into the RFC 5322 message that Odoo processes."""

import base64
import binascii
import email
import email.policy
import re
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

from odoo.addons.lettermint_mail.transport import LOCAL_HOSTS, DeliveryError

MAX_DOWNLOAD = 50 * 1024 * 1024
TIMEOUT = (10, 60)


class InboundError(DeliveryError):
    """An inbound message that cannot be read now. Odoo tries again later."""


def allowed_download(url, allow_local=False):
    """Accept only HTTPS addresses of Lettermint.

    Local addresses are accepted only with allow_local, for a local Lettermint instance.
    """
    if not isinstance(url, str) or not url or "\\" in url or any(ord(c) < 33 for c in url):
        return False
    try:
        parts = urlsplit(url)
        # requests parses the address with urllib3. Check the host that urllib3 sees, and make
        # sure that both parsers agree, so that the download goes to the host that is checked.
        parsed = parse_url(url)
    except (ValueError, LocationParseError):
        return False
    host = (parsed.host or "").lower().strip("[]")
    if (
        parsed.auth
        or parts.username is not None
        or host != (parts.hostname or "").lower()
        or parsed.scheme != parts.scheme.lower()
    ):
        return False
    if allow_local and host in LOCAL_HOSTS:
        return parsed.scheme in ("http", "https")
    return parsed.scheme == "https" and (host == "lettermint.co" or host.endswith(".lettermint.co"))


def download(url, allow_local=False):
    """Download a signed Lettermint URL without following redirects."""
    if not allowed_download(url, allow_local):
        raise InboundError("The download address of the message is not a Lettermint address.")
    try:
        with requests.get(url, timeout=TIMEOUT, allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise InboundError(
                    f"Lettermint returned HTTP {response.status_code} for the message download."
                )
            data = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                data.extend(chunk)
                if len(data) > MAX_DOWNLOAD:
                    raise InboundError("The message is larger than 50 MB.")
            return bytes(data)
    except requests.RequestException:
        raise InboundError("Cannot download the message from Lettermint.") from None


def _address(value):
    if not isinstance(value, dict) or not value.get("email"):
        return None
    name = _clean(value.get("name") or "")
    try:
        return formataddr((name, value["email"]), charset="utf-8")
    except UnicodeEncodeError:
        # An address with non-ASCII characters. The email package encodes the header.
        return f'"{name}" <{value["email"]}>' if name else value["email"]


def _clean(value):
    # Header values cannot contain line breaks.
    return " ".join(str(value).splitlines())


def build_message(data, allow_local=False):
    """Build the message from the parsed event data, when the original message is not available."""
    message = EmailMessage()
    standard = {"from", "to", "cc", "reply-to", "subject", "date", "delivered-to"}
    for header in data.get("headers") or []:
        if not isinstance(header, dict) or not isinstance(header.get("name"), str):
            continue
        name = header["name"]
        lowered = name.lower()
        if lowered in standard or lowered.startswith("content-") or lowered == "mime-version":
            continue
        values = header.get("value")
        for value in values if isinstance(values, list) else [values]:
            if value is None:
                continue
            try:
                message[name] = _clean(value)
            except ValueError:
                # A header that a message can have once, such as Message-ID, appeared again.
                continue
    sender = _address(data.get("from"))
    if sender:
        message["From"] = sender
    to = [address for address in map(_address, data.get("to") or []) if address]
    if to:
        message["To"] = ", ".join(to)
    cc = [address for address in map(_address, data.get("cc") or []) if address]
    if cc:
        message["Cc"] = ", ".join(cc)
    if isinstance(data.get("reply_to"), str) and data["reply_to"]:
        message["Reply-To"] = _clean(data["reply_to"])
    message["Subject"] = _clean(data.get("subject") or "")
    if isinstance(data.get("date"), str):
        try:
            message["Date"] = format_datetime(
                datetime.fromisoformat(data["date"].replace("Z", "+00:00"))
            )
        except ValueError:
            pass
    body = data.get("body") if isinstance(data.get("body"), dict) else {}
    text, html = body.get("text"), body.get("html")
    if text:
        message.set_content(text)
        if html:
            message.add_alternative(html, subtype="html")
    elif html:
        message.set_content(html, subtype="html")
    else:
        message.set_content("")
    for attachment in data.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        if attachment.get("content"):
            try:
                content = base64.b64decode(attachment["content"], validate=True)
            except (binascii.Error, ValueError):
                raise InboundError("An attachment of the message is not valid Base64.") from None
        elif attachment.get("url"):
            content = download(attachment["url"], allow_local)
        else:
            continue
        content_type, params = _content_type(attachment.get("content_type"))
        maintype, _sep, subtype = content_type.partition("/")
        content_id = attachment.get("content_id")
        options = {
            "filename": attachment.get("filename") or "attachment",
            "disposition": "inline" if content_id else "attachment",
            "cid": f"<{content_id.strip('<>')}>" if content_id else None,
        }
        if content_type == "message/rfc822":
            # A forwarded email. Attach it as a message, so that it stays readable.
            message.add_attachment(
                email.message_from_bytes(content, policy=email.policy.default), **options
            )
            continue
        message.add_attachment(
            content, maintype=maintype, subtype=subtype, params=params, **options
        )
    return message.as_bytes()


def _content_type(value):
    """Split a content type into the type and its parameters, without the charset."""
    parts = [part.strip() for part in str(value or "").split(";")]
    content_type = parts[0].lower() if "/" in parts[0] else "application/octet-stream"
    params = {}
    for part in parts[1:]:
        key, sep, param = part.partition("=")
        if sep and key.strip().lower() not in ("charset", "name"):
            params[key.strip().lower()] = param.strip().strip('"')
    return content_type, params


def add_delivered_to(raw, recipient):
    """Add the envelope recipient, so that Odoo also finds an alias that was in Bcc.

    Odoo reads every Delivered-To header, so an earlier one from another server stays.
    """
    if not recipient:
        return raw
    recipient = _clean(recipient)
    head = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0]
    known = rb"(?im)^delivered-to:[ \t]*<?" + re.escape(recipient.encode()) + rb">?[ \t]*\r?$"
    if re.search(known, head):
        return raw
    return f"Delivered-To: {recipient}\r\n".encode() + raw


def message_bytes(data, allow_local=False):
    """Return the original message, or a message built from the event data.

    allow_local accepts downloads from a local Lettermint instance. Use it only when the
    configured API address is local.
    """
    raw = data.get("raw") if isinstance(data.get("raw"), dict) else {}
    if raw.get("url"):
        content = download(raw["url"], allow_local)
    else:
        content = build_message(data, allow_local)
    return add_delivered_to(content, data.get("recipient"))
