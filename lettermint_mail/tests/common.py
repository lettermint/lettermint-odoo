import hashlib
import hmac
import itertools
import time
from unittest.mock import patch

from ..team_api import TeamApiError

SETUP_TOKEN = "lm_team_setup-secret"
PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "22222222-2222-4222-8222-222222222222"


class FakeLettermint:
    """A small in-memory Team API. It records every call."""

    def __init__(self):
        self.calls = []
        self.fail = {}
        self.ids = (f"00000000-0000-4000-8000-{number:012d}" for number in itertools.count(1))
        self.projects = [
            {"id": PROJECT, "name": "Shop", "delivery_mode": "live"},
            {"id": OTHER_PROJECT, "name": "Other", "delivery_mode": "sandbox"},
        ]
        self.routes = {
            PROJECT: [
                {
                    "id": "r1",
                    "slug": "outgoing",
                    "name": "Outgoing",
                    "route_type": "transactional",
                    "is_default": True,
                },
                {
                    "id": "r2",
                    "slug": "broadcast",
                    "name": "Broadcast",
                    "route_type": "broadcast",
                    "is_default": False,
                },
                {
                    "id": "r3",
                    "slug": "inbound",
                    "name": "Inbound",
                    "route_type": "inbound",
                    "is_default": False,
                },
            ],
            OTHER_PROJECT: [
                {
                    "id": "r4",
                    "slug": "outgoing",
                    "name": "Outgoing",
                    "route_type": "transactional",
                    "is_default": True,
                },
            ],
        }
        self.domains = [
            {"id": "d1", "domain": "example.com", "status": "verified", "projects": []},
            {
                "id": "d2",
                "domain": "limited.example.com",
                "status": "verified",
                "projects": [{"id": OTHER_PROJECT}],
            },
        ]
        self.tokens = {}
        self.webhooks = {}
        self.deliveries = []
        self.webhook_secret = True
        self.suppressions = {}
        self.refuse = set()
        self.existing = set()
        self.created_routes = {}
        self.mx_ok = False

    def request(self, client, method, path, payload=None, params=None):
        self.calls.append((method, path, payload, client._token))
        key = (method, path)
        if key in self.fail:
            raise self.fail[key]
        if method == "POST" and path.startswith("/projects/") and path.endswith("/routes"):
            route_id = next(self.ids)
            route = dict(
                payload,
                id=route_id,
                slug="odoo-incoming-email",
                project_id=path.split("/")[2],
                inbound_domain_verified_at=None,
            )
            self.created_routes[route_id] = route
            return {"data": route, "message": "created"}
        if path.startswith("/routes/"):
            route_id = path.split("/")[2]
            if route_id not in self.created_routes:
                raise TeamApiError("Lettermint returned HTTP 404.", 404)
            if method == "GET":
                return self.created_routes[route_id]
            if method == "DELETE":
                del self.created_routes[route_id]
                return {}
            if method == "POST" and path.endswith("/verify-inbound-domain"):
                if not self.mx_ok:
                    raise TeamApiError("Lettermint returned HTTP 422.", 422)
                self.created_routes[route_id]["inbound_domain_verified_at"] = "2026-11-30T12:00:00Z"
                return {"data": {"verified": True}}
        if path == "/suppressions" and method == "POST":
            emails = payload.get("emails") or [payload.get("email")]
            if set(emails) & self.refuse:
                raise TeamApiError("Lettermint returned HTTP 422. The emails.0 must be valid.", 422)
            created, skipped = [], []
            for email in emails:
                if email in self.existing:
                    skipped.append(email)
                    continue
                suppression_id = next(self.ids)
                self.suppressions[suppression_id] = {
                    "id": suppression_id,
                    "type": "email",
                    "value": email,
                    "reason": payload["reason"],
                    "scope": payload["scope"],
                    "project_id": payload.get("project_id"),
                    "route_id": None,
                    "applies_to": payload.get("applies_to"),
                }
                created.append(email)
            return {"data": {"created": created, "skipped": skipped}, "message": "added"}
        if path == "/suppressions" and method == "GET":
            params = params or {}
            items = [
                item
                for item in self.suppressions.values()
                if params.get("filter[value]", "") in item["value"]
                and all(
                    item[key] == params[f"filter[{key}]"]
                    for key in ("scope", "project_id", "reason")
                    if f"filter[{key}]" in params
                )
            ]
            return {"data": items, "next_cursor": None}
        if path.startswith("/suppressions/") and method == "DELETE":
            if self.suppressions.pop(path.split("/")[2], None) is None:
                raise TeamApiError("Lettermint returned HTTP 404.", 404)
            return {}
        if method == "GET" and path == "/projects":
            return {"data": self.projects, "next_cursor": None}
        if method == "GET" and path.startswith("/projects/") and path.endswith("/routes"):
            return {"data": self.routes[path.split("/")[2]], "next_cursor": None}
        if method == "GET" and path.startswith("/projects/"):
            # Lettermint returns single resources without a data object.
            return next(p for p in self.projects if p["id"] == path.split("/")[2])
        if method == "GET" and path == "/domains":
            return {
                "data": [d for d in self.domains if d["status"] == "verified"],
                "next_cursor": None,
            }
        if method == "GET" and path.startswith("/domains/"):
            return next(d for d in self.domains if d["id"] == path.split("/")[2])
        if method == "POST" and path.endswith("/api-tokens"):
            token_id = next(self.ids)
            prefix = "lm_team_" if path.startswith("/team") else "lm_project_"
            self.tokens[token_id] = dict(payload, path=path)
            return {"data": {"id": token_id, "token": prefix + token_id, "expires_at": None}}
        if method == "POST" and path == "/webhooks":
            webhook_id = next(self.ids)
            self.webhooks[webhook_id] = dict(payload, id=webhook_id)
            secret = {"secret": "whsec_" + webhook_id} if self.webhook_secret else {}
            return {"data": dict(payload, id=webhook_id, **secret)}
        if method == "POST" and path.endswith("/test"):
            return {"message": "sent", "delivery_id": next(self.ids)}
        if method == "GET" and path.endswith("/deliveries"):
            return {"data": self.deliveries, "next_cursor": None}
        if method == "GET" and path.startswith("/webhooks/"):
            return self.webhooks[path.split("/")[2]]
        if method == "PUT" and path.startswith("/webhooks/"):
            self.webhooks[path.split("/")[2]].update(payload)
            return {"data": self.webhooks[path.split("/")[2]]}
        if method == "DELETE":
            item = path.rstrip("/").split("/")[-1]
            if path.startswith("/webhooks/"):
                if item not in self.webhooks:
                    raise TeamApiError("Lettermint returned HTTP 404.", 404)
                del self.webhooks[item]
            elif item in self.tokens:
                del self.tokens[item]
            else:
                raise TeamApiError("Lettermint returned HTTP 404.", 404)
            return {}
        raise AssertionError(f"Unexpected Team API call: {method} {path}")

    def patch(self):
        fake = self

        def request(client, method, path, payload=None, params=None):
            return fake.request(client, method, path, payload, params)

        return patch("odoo.addons.lettermint_mail.team_api.TeamClient.request", request)

    def paths(self, method=None):
        return [
            path
            for call_method, path, _payload, _token in self.calls
            if method in (None, call_method)
        ]


def sign(secret, body, timestamp=None):
    timestamp = str(int(time.time()) if timestamp is None else timestamp)
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {
        "X-Lettermint-Signature": f"t={timestamp},v1={digest}",
        "X-Lettermint-Delivery": timestamp,
        "Content-Type": "application/json",
    }
