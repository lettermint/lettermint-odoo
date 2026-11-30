"""Call the Lettermint Team API with a team API token."""

import json

import requests

from .transport import DeliveryError, api_url

TIMEOUT = (10, 30)
MAX_PAGES = 100


class TeamApiError(DeliveryError):
    """A Team API error that is safe to show to an administrator."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _api_message(response):
    """Return the API error text without request data, or an empty string."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    errors = body.get("errors")
    if isinstance(errors, dict):
        for messages in errors.values():
            if isinstance(messages, list) and messages and isinstance(messages[0], str):
                return messages[0][:300]
    message = body.get("message")
    return message[:300] if isinstance(message, str) else ""


class TeamClient:
    def __init__(self, token, base_url=None):
        if not token:
            raise TeamApiError("Enter a team API token.")
        self._token = token
        try:
            self._base_url = api_url(base_url)
        except DeliveryError as error:
            raise TeamApiError(str(error)) from None

    def request(self, method, path, payload=None, params=None):
        headers = {
            "Authorization": "Bearer " + self._token,
            "Accept": "application/json",
            "User-Agent": "lettermint-odoo/0.1.0",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        try:
            response = requests.request(
                method,
                self._base_url + path,
                headers=headers,
                data=data,
                params=params,
                timeout=TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise TeamApiError(
                "Cannot reach Lettermint. Check the connection and try again."
            ) from None
        try:
            if not 200 <= response.status_code < 300:
                details = {
                    401: "Check the team API token. It can be expired or deleted.",
                    403: "The team API token does not have the required access, "
                    "or the IP allowlist blocks this server.",
                    404: "The Lettermint resource does not exist.",
                    429: "The rate limit was reached. Try again in one minute.",
                }
                message = _api_message(response)
                raise TeamApiError(
                    f"Lettermint returned HTTP {response.status_code}. "
                    + details.get(response.status_code, "")
                    + (f" {message}" if message else ""),
                    response.status_code,
                )
            if response.status_code == 204 or not response.content:
                return {}
            try:
                body = response.json()
            except ValueError:
                raise TeamApiError("Lettermint returned an invalid response.") from None
            if not isinstance(body, dict):
                raise TeamApiError("Lettermint returned an invalid response.")
            return body
        finally:
            response.close()

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def post(self, path, payload=None):
        return self.request("POST", path, payload=payload if payload is not None else {})

    def put(self, path, payload):
        return self.request("PUT", path, payload=payload)

    def delete(self, path):
        return self.request("DELETE", path)

    def data(self, path, params=None):
        """Return a single resource. Lettermint returns some resources inside a data object."""
        body = self.get(path, params)
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        if not isinstance(data.get("id"), str):
            raise TeamApiError("Lettermint returned an invalid response.")
        return data

    def list(self, path, params=None):
        """Return all items of a paginated list."""
        params = dict(params or {}, **{"page[size]": 100})
        items = []
        for _page in range(MAX_PAGES):
            body = self.get(path, dict(params))
            data = body.get("data")
            if not isinstance(data, list):
                raise TeamApiError("Lettermint returned an invalid response.")
            items.extend(item for item in data if isinstance(item, dict))
            cursor = body.get("next_cursor")
            if not cursor:
                return items
            params["page[cursor]"] = cursor
        raise TeamApiError("The Lettermint list is too long to load.")
