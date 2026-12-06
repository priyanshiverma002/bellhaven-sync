"""Thin client for the Bellhaven CRM sandbox API.

The token is read from the BELLHAVEN_TOKEN environment variable. It is never
written to disk by this project.
"""

from __future__ import annotations

import os
import time

import requests

BASE_URL = os.environ.get(
    "BELLHAVEN_BASE_URL", "https://analyst-assessment-production.up.railway.app"
)
API = BASE_URL + "/api/v1"


class CRMError(RuntimeError):
    pass


class CRM:
    def __init__(self, token: str | None = None, session: requests.Session | None = None):
        token = token or os.environ.get("BELLHAVEN_TOKEN")
        if not token:
            raise CRMError("Set BELLHAVEN_TOKEN to your CRM API token")
        self.token = token
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}"})

    # -- low level -------------------------------------------------------
    def _req(self, method: str, path: str, **kw):
        last = None
        for attempt in range(4):
            r = self.s.request(method, API + path, timeout=30, **kw)
            if r.status_code < 500 and r.status_code != 429:
                break
            last = r
            time.sleep(1.5 * (attempt + 1))
        else:
            r = last
        if r.status_code >= 400:
            raise CRMError(f"{method} {path} -> {r.status_code}: {r.text[:500]}")
        return r.json() if r.content else {}

    @staticmethod
    def _unwrap(body):
        # The list endpoints wrap rows in {"data": [...]}. Single-object
        # endpoints may or may not; accept both.
        if isinstance(body, dict) and "data" in body and isinstance(body["data"], dict):
            return body["data"]
        return body

    def _all(self, path: str, **params) -> list[dict]:
        out, page = [], 1
        while True:
            body = self._req("GET", path, params={**params, "page": page, "page_size": 100})
            rows = body.get("data", [])
            out.extend(rows)
            total = body.get("total")
            if not rows or (total is not None and len(out) >= total) or len(rows) < 100:
                return out
            page += 1

    # -- accounts / contacts --------------------------------------------
    def accounts(self) -> list[dict]:
        return self._all("/accounts")

    def contacts(self) -> list[dict]:
        return self._all("/contacts")

    def get_account(self, account_id: str) -> dict:
        return self._unwrap(self._req("GET", f"/accounts/{account_id}"))

    def update_account(self, account_id: str, fields: dict) -> dict:
        return self._unwrap(self._req("PATCH", f"/accounts/{account_id}", json=fields))

    def create_account(self, fields: dict) -> dict:
        body = self._unwrap(self._req("POST", "/accounts", json=fields))
        if not body.get("account_id"):
            raise CRMError(f"create returned no account_id: {body}")
        return body

    def browser_url(self, account_id: str | None = None) -> str:
        url = f"{BASE_URL}/crm/{self.token}/accounts"
        return f"{url}/{account_id}" if account_id else url
