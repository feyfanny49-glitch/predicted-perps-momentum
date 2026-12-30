"""predicted.gg REST client for Meridian Perps Momentum (stdlib urllib only).

Endpoints used:
  GET  /v1/account
  GET  /v1/positions
  GET  /v1/orders?status=...&limit=...
  POST /v1/orders

The API key is only ever put in the Authorization header; it is never printed
or included in BrokerError messages.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DEFAULT_API_URL = "https://api.predicted.gg"
USER_AGENT = "predicted-perps-week-01-meridian"
TIMEOUT_SEC = 30
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
BODY_SNIPPET = 400


class BrokerError(RuntimeError):
    """HTTP or transport error talking to predicted.gg."""

    def __init__(self, message: str, status: int | None = None, body: str = "", path: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body
        self.path = path


def resolve_api_url() -> str:
    """PREDICTED_API_URL or CT_API_URL or the public default."""
    return (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or DEFAULT_API_URL
    )


def client_order_id(commit8: str, n: int) -> str:
    """Return ``mf1.<commit8>.<n>`` for an 8-char lowercase hex commit and int n."""
    commit = str(commit8).strip()
    if not COMMIT8_RE.fullmatch(commit):
        raise ValueError("commit8 must be exactly 8 lowercase hex characters")
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError("order sequence number must be a non-negative integer")
    return f"mf1.{commit}.{n}"


def _header_truthy(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() not in ("", "0", "false", "no")


class Broker:
    """Minimal predicted.gg client with explicit error metadata."""

    def __init__(self, api_key: str, base_url: str | None = None, timeout: float = TIMEOUT_SEC) -> None:
        self.api_key = str(api_key or "")
        self.base_url = (base_url or resolve_api_url()).rstrip("/")
        self.timeout = float(timeout)
        self.last_replayed = False

    def _headers(self, method: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if method.upper() == "POST":
            headers["Content-Type"] = "application/json"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, str], str]:
        url = f"{self.base_url}{path}"
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = Request(url, data=data, method=method, headers=self._headers(method))
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status = int(getattr(response, "status", None) or response.getcode())
                headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
                body = response.read().decode("utf-8", errors="replace")
                return status, headers, body
        except HTTPError as exc:
            try:
                raw_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_body = ""
            snippet = raw_body[:BODY_SNIPPET]
            raise BrokerError(
                f"HTTP {exc.code} {method} {path}: {snippet}",
                status=int(exc.code),
                body=snippet,
                path=path,
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise BrokerError(f"{method} {path} failed: {exc}", status=None, body="", path=path) from exc

    def _parse_json(self, body: str, method: str, path: str, status: int) -> Any:
        try:
            return json.loads(body)
        except (json.JSONDecodeError, ValueError) as exc:
            snippet = body[:BODY_SNIPPET]
            raise BrokerError(
                f"invalid JSON from {method} {path} (HTTP {status}): {snippet}",
                status=status,
                body=snippet,
                path=path,
            ) from exc

    def _get_json(self, path: str) -> Any:
        status, _headers, body = self._request("GET", path)
        if status < 200 or status >= 300:
            snippet = body[:BODY_SNIPPET]
            raise BrokerError(
                f"HTTP {status} GET {path}: {snippet}",
                status=status,
                body=snippet,
                path=path,
            )
        return self._parse_json(body, "GET", path, status)

    def get_account(self) -> dict[str, Any]:
        document = self._get_json("/v1/account")
        if not isinstance(document, dict):
            raise BrokerError("GET /v1/account did not return a JSON object", path="/v1/account")
        return document

    def get_positions(self) -> list[dict[str, Any]]:
        document = self._get_json("/v1/positions")
        if not isinstance(document, dict):
            raise BrokerError("GET /v1/positions did not return a JSON object", path="/v1/positions")
        items = document.get("items", [])
        if not isinstance(items, list):
            raise BrokerError("GET /v1/positions: items is not a list", path="/v1/positions")
        return items

    def get_orders(self, status: str = "all", limit: int = 100) -> list[dict[str, Any]]:
        query = urlencode({"status": status, "limit": str(limit)})
        path = f"/v1/orders?{query}"
        document = self._get_json(path)
        if not isinstance(document, dict):
            raise BrokerError(f"GET {path} did not return a JSON object", path=path)
        items = document.get("items", [])
        if not isinstance(items, list):
            raise BrokerError(f"GET {path}: items is not a list", path=path)
        return items

    def place_order(self, payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """POST /v1/orders. Returns ``(order, receipt)`` and sets ``last_replayed``."""
        status, headers, body = self._request("POST", "/v1/orders", payload=payload)
        if status not in (200, 201, 202):
            snippet = body[:BODY_SNIPPET]
            raise BrokerError(
                f"HTTP {status} POST /v1/orders: {snippet}",
                status=status,
                body=snippet,
                path="/v1/orders",
            )
        document = self._parse_json(body, "POST", "/v1/orders", status)
        if not isinstance(document, dict):
            raise BrokerError("POST /v1/orders did not return a JSON object", path="/v1/orders")
        self.last_replayed = _header_truthy(headers.get("idempotent-replayed"))
        order = document.get("order")
        receipt = document.get("receipt")
        if not isinstance(order, dict):
            order = {}
        if not isinstance(receipt, dict):
            receipt = {}
        return order, receipt
