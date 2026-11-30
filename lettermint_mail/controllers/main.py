import hashlib
import hmac
import json
import logging
import time

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)

TOLERANCE = 300


class SignatureError(Exception):
    pass


def verify_signature(secret, body, signature_header, delivery_header, now=None):
    """Verify a Lettermint webhook signature. Raise SignatureError with a short reason."""
    if not signature_header:
        raise SignatureError("signature_header_missing")
    timestamp = None
    signatures = []
    for element in signature_header.split(","):
        key, _sep, value = element.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1" and value:
            signatures.append(value)
    if not timestamp or not (timestamp.isascii() and timestamp.isdigit()) or not signatures:
        raise SignatureError("signature_header_malformed")
    if not delivery_header:
        raise SignatureError("delivery_header_missing")
    if delivery_header.strip() != timestamp:
        raise SignatureError("delivery_timestamp_mismatch")
    if abs(int(now if now is not None else time.time()) - int(timestamp)) > TOLERANCE:
        raise SignatureError("timestamp_out_of_tolerance")
    expected = hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    if not any(hmac.compare_digest(expected.encode(), sig.encode()) for sig in signatures):
        raise SignatureError("signature_mismatch")


def parse_envelope(body):
    try:
        envelope = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if (
        not isinstance(envelope, dict)
        or not isinstance(envelope.get("id"), str)
        or not envelope["id"]
        or not isinstance(envelope.get("event"), str)
        or not envelope["event"]
        or not isinstance(envelope.get("data", {}), dict)
    ):
        return None
    return envelope


class LettermintWebhook(http.Controller):
    @http.route(
        "/lettermint/webhook/<string:key>",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def receive(self, key, **_kwargs):
        connection = (
            request.env["lettermint.connection"].sudo().search([("webhook_key", "=", key)], limit=1)
        )
        if not connection or not connection.webhook_secret:
            return request.make_json_response({"error": "unknown_webhook"}, status=404)
        body = request.httprequest.get_data()
        headers = request.httprequest.headers
        try:
            verify_signature(
                connection.webhook_secret,
                body,
                headers.get("X-Lettermint-Signature"),
                headers.get("X-Lettermint-Delivery"),
            )
        except SignatureError as error:
            _logger.warning("Rejected a Lettermint webhook delivery: %s", error)
            return request.make_json_response({"error": str(error)}, status=401)
        envelope = parse_envelope(body)
        if envelope is None:
            return request.make_json_response({"error": "payload_invalid"}, status=400)
        request.env["lettermint.event"].sudo()._store(connection, envelope)
        return request.make_json_response({"ok": True})
