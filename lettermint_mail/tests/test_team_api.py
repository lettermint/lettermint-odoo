import json
from unittest.mock import Mock, patch

import requests

from odoo.tests import TransactionCase, tagged

from ..team_api import TeamApiError, TeamClient

TOKEN = "lm_team_secret-token"


def response(status=200, body=None):
    result = Mock(status_code=status, content=b"" if body is None else json.dumps(body).encode())
    result.json.return_value = body
    if body is None:
        result.json.side_effect = ValueError
    return result


@tagged("post_install", "-at_install")
class TestTeamApi(TransactionCase):
    def test_request_headers_and_pagination(self):
        pages = [
            response(200, {"data": [{"id": "1"}], "next_cursor": "abc"}),
            response(200, {"data": [{"id": "2"}], "next_cursor": None}),
        ]
        with patch(
            "odoo.addons.lettermint_mail.team_api.requests.request", side_effect=pages
        ) as request:
            items = TeamClient(TOKEN, "http://localhost/v1").list("/projects")
        self.assertEqual(items, [{"id": "1"}, {"id": "2"}])
        first, second = request.call_args_list
        self.assertEqual(first.args, ("GET", "http://localhost/v1/projects"))
        self.assertEqual(first.kwargs["headers"]["Authorization"], "Bearer " + TOKEN)
        self.assertFalse(first.kwargs["allow_redirects"])
        self.assertEqual(first.kwargs["params"], {"page[size]": 100})
        self.assertEqual(second.kwargs["params"]["page[cursor]"], "abc")

    def test_payload_and_empty_response(self):
        with patch(
            "odoo.addons.lettermint_mail.team_api.requests.request", return_value=response(204)
        ) as request:
            self.assertEqual(TeamClient(TOKEN).delete("/webhooks/1"), {})
            TeamClient(TOKEN).post("/webhooks", {"name": "Odoo"})
        self.assertEqual(request.call_args.kwargs["data"], b'{"name":"Odoo"}')
        self.assertEqual(request.call_args.kwargs["headers"]["Content-Type"], "application/json")
        self.assertEqual(request.call_args.args[1], "https://api.lettermint.co/v1/webhooks")

    def test_errors_are_safe(self):
        cases = [
            (401, {"message": "Unauthenticated."}, "Check the team API token"),
            (403, {"message": "This token cannot grant: write:routes."}, "write:routes"),
            (422, {"message": "Invalid", "errors": {"url": ["The url must use HTTPS."]}}, "HTTPS"),
            (500, None, "HTTP 500"),
        ]
        for status, body, expected in cases:
            with self.subTest(status=status):
                with patch(
                    "odoo.addons.lettermint_mail.team_api.requests.request",
                    return_value=response(status, body),
                ):
                    with self.assertRaises(TeamApiError) as error:
                        TeamClient(TOKEN).get("/projects")
                self.assertIn(expected, str(error.exception))
                self.assertEqual(error.exception.status, status)
                self.assertNotIn(TOKEN, str(error.exception))
        with patch(
            "odoo.addons.lettermint_mail.team_api.requests.request",
            side_effect=requests.ConnectionError(TOKEN),
        ):
            with self.assertRaises(TeamApiError) as error:
                TeamClient(TOKEN).get("/projects")
        self.assertNotIn(TOKEN, str(error.exception))
        with self.assertRaises(TeamApiError):
            TeamClient("")
        with self.assertRaises(TeamApiError):
            TeamClient(TOKEN, "http://api.example.com/v1")

    def test_single_resource_shapes(self):
        for body in ({"id": "p1", "name": "Shop"}, {"data": {"id": "p1", "name": "Shop"}}):
            with patch(
                "odoo.addons.lettermint_mail.team_api.requests.request",
                return_value=response(200, body),
            ):
                self.assertEqual(TeamClient(TOKEN).data("/projects/p1")["name"], "Shop")
        with patch(
            "odoo.addons.lettermint_mail.team_api.requests.request",
            return_value=response(200, {"message": "ok"}),
        ):
            with self.assertRaises(TeamApiError):
                TeamClient(TOKEN).data("/projects/p1")
