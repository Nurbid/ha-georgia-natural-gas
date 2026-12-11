"""Tests for the gng.com Livewire portal client."""

from __future__ import annotations

import base64
import html
import json
from datetime import date
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from custom_components.gng.api import GNGAuthenticationError, GNGError
from custom_components.gng.portal import (
    PortalClient,
    parse_bill_page,
    parse_login_page,
)


def _snapshot(
    *,
    name: str,
    snap_id: str,
    data: dict,
    parent: list | None = None,
) -> str:
    memo = {
        "id": snap_id,
        "name": name,
        "path": "my-gng",
        "method": "GET",
        "children": {},
        "locale": "en",
    }
    if parent is not None:
        memo["parent"] = parent
    return json.dumps(
        {"data": data, "memo": memo, "checksum": f"checksum-{snap_id}"},
        separators=(",", ":"),
    )


def _login_html() -> tuple[str, str]:
    password_snapshot = _snapshot(
        name="csi::auth.csi-login-form",
        snap_id="password-form",
        parent=["container", "csi-password-login"],
        data={"username": None, "password": None, "credentialsMismatch": False},
    )
    header_snapshot = _snapshot(
        name="csi::auth.csi-login-form",
        snap_id="header-form",
        data={"username": None, "password": None, "credentialsMismatch": False},
    )
    ssn_snapshot = _snapshot(
        name="csi::auth.home-login-form",
        snap_id="ssn-form",
        parent=["container", "csi-home-login"],
        data={"firstName": None, "lastName": None, "lastFourSSN": None},
    )
    page = (
        "<html><head>"
        '<meta name="csrf-token" content="csrf-test">'
        "</head><body>"
        f'<div wire:id="header" wire:snapshot="{html.escape(header_snapshot, quote=True)}"></div>'
        f'<div wire:id="ssn" wire:snapshot="{html.escape(ssn_snapshot, quote=True)}"></div>'
        f'<div wire:id="password" wire:snapshot="{html.escape(password_snapshot, quote=True)}"></div>'
        "</body></html>"
    )
    return page, password_snapshot


def _bill_html(snapshot: str) -> str:
    return (
        "<html><head>"
        '<meta name="csrf-token" content="csrf-bill">'
        "</head><body>"
        f'<div wire:id="bill" wire:snapshot="{html.escape(snapshot, quote=True)}"></div>'
        "</body></html>"
    )


def _bill_snapshot() -> str:
    return _snapshot(
        name="csi::livewire.pages.my-bill.index",
        snap_id="bill",
        data={"activeTab": "billing"},
    )


def _download_response(snapshot: str, csv_text: str, filename: str) -> dict:
    encoded = base64.b64encode(csv_text.encode("utf-8")).decode("ascii")
    return {
        "components": [
            {
                "snapshot": snapshot,
                "effects": {
                    "download": {
                        "name": filename,
                        "content": encoded,
                        "contentType": "text/csv",
                    }
                },
            }
        ],
        "assets": [],
    }


class FakeResponse:
    """Minimal aiohttp response stand-in."""

    def __init__(
        self,
        *,
        status: int,
        body: str,
        path: str,
        content_type: str = "text/html",
    ) -> None:
        self.status = status
        self._body = body
        self.headers = {"Content-Type": content_type}
        self.url = SimpleNamespace(path=path)

    async def text(self) -> str:
        return self._body

    async def json(self, content_type=None) -> dict:
        return json.loads(self._body)

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args) -> bool:
        return False


class FakeSession:
    """Records portal calls and returns scripted responses."""

    def __init__(self, responses: dict[tuple[str, str], FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict | None]] = []
        self.closed = False

    def get(self, url: str, headers=None):
        path = urlparse(url).path
        self.calls.append(("GET", path, headers))
        try:
            return self.responses[("GET", path)]
        except KeyError as err:
            raise AssertionError(f"Unexpected GET {path}") from err

    def post(self, url: str, json=None, headers=None):
        path = urlparse(url).path
        self.calls.append(("POST", path, json, headers))
        try:
            return self.responses[("POST", path)]
        except KeyError as err:
            raise AssertionError(f"Unexpected POST {path}") from err


def test_parse_login_page_uses_password_form_only() -> None:
    """The password panel is the login snapshot, not the header or SSN forms."""

    page, password_snapshot = _login_html()

    parsed = parse_login_page(page)

    assert parsed.csrf == "csrf-test"
    assert parsed.snapshot == password_snapshot
    assert "csi-password-login" in parsed.snapshot
    assert "lastFourSSN" not in parsed.snapshot


def test_login_posts_password_form_snapshot_and_follows_redirect() -> None:
    """Login sends the server snapshot plus username, password, and login()."""

    login_html, password_snapshot = _login_html()
    bill_snapshot = _bill_snapshot()
    login_response = {
        "components": [
            {
                "snapshot": password_snapshot,
                "effects": {"redirect": "/my-account/my-bill"},
            }
        ],
        "assets": [],
    }
    session = FakeSession(
        {
            ("GET", "/my-gng"): FakeResponse(
                status=200,
                body=login_html,
                path="/my-gng",
            ),
            ("POST", "/livewire/update"): FakeResponse(
                status=200,
                body=json.dumps(login_response),
                path="/livewire/update",
                content_type="application/json",
            ),
            ("GET", "/my-account/my-bill"): FakeResponse(
                status=200,
                body=_bill_html(bill_snapshot),
                path="/my-account/my-bill",
            ),
        }
    )
    client = PortalClient(session, "user@example.com", "secret")

    asyncio_run(client.login())

    post = next(call for call in session.calls if call[0] == "POST")
    body = post[2]
    headers = {key.lower(): value for key, value in post[3].items()}
    assert headers["content-type"] == "application/json"
    assert headers["x-livewire"] == ""
    component = body["components"][0]
    assert body["_token"] == "csrf-test"
    assert component["snapshot"] == password_snapshot
    assert component["updates"] == {
        "username": "user@example.com",
        "password": "secret",
    }
    assert component["calls"] == [{"path": "", "method": "login", "params": []}]
    assert session.calls[-1][0:2] == ("GET", "/my-account/my-bill")


def test_login_rejects_credentials_mismatch() -> None:
    """A Livewire mismatch flag is an authentication failure."""

    login_html, password_snapshot = _login_html()
    mismatch = json.loads(password_snapshot)
    mismatch["data"]["credentialsMismatch"] = True
    login_response = {
        "components": [
            {"snapshot": json.dumps(mismatch), "effects": {}}
        ],
        "assets": [],
    }
    session = FakeSession(
        {
            ("GET", "/my-gng"): FakeResponse(
                status=200,
                body=login_html,
                path="/my-gng",
            ),
            ("POST", "/livewire/update"): FakeResponse(
                status=200,
                body=json.dumps(login_response),
                path="/livewire/update",
                content_type="application/json",
            ),
        }
    )
    client = PortalClient(session, "user@example.com", "wrong")

    with pytest.raises(GNGAuthenticationError):
        asyncio_run(client.login())


def test_download_billing_history_decodes_csv() -> None:
    """downloadBillingHistory returns the UTF-8 CSV from effects.download."""

    login_html, password_snapshot = _login_html()
    bill_snapshot = _bill_snapshot()
    next_snapshot = _snapshot(
        name="csi::livewire.pages.my-bill.index",
        snap_id="bill-2",
        data={"activeTab": "billing"},
    )
    csv_text = (
        '"Bill Date","Days in Service Period","Gas Used (Therms)"\n'
        '"=""12/04/26""",29,43.39\n'
    )
    session = FakeSession(
        {
            ("GET", "/my-gng"): FakeResponse(
                status=200,
                body=login_html,
                path="/my-gng",
            ),
            ("GET", "/my-account/my-bill"): FakeResponse(
                status=200,
                body=_bill_html(bill_snapshot),
                path="/my-account/my-bill",
            ),
        }
    )
    posts = [
        {
            "components": [
                {
                    "snapshot": password_snapshot,
                    "effects": {"redirect": "/my-account/my-bill"},
                }
            ],
            "assets": [],
        },
        _download_response(next_snapshot, csv_text, "billing-history.csv"),
    ]

    def post(url: str, json=None, headers=None):
        path = urlparse(url).path
        session.calls.append(("POST", path, json, headers))
        body = posts.pop(0)
        return FakeResponse(
            status=200,
            body=json_module_dumps(body),
            path=path,
            content_type="application/json",
        )

    session.post = post
    client = PortalClient(session, "user@example.com", "secret")

    async def scenario() -> str:
        await client.login()
        return await client.download_billing_history()

    downloaded = asyncio_run(scenario())

    assert downloaded == csv_text
    download_call = session.calls[-1][2]["components"][0]
    assert download_call["snapshot"] == bill_snapshot
    assert download_call["calls"] == [
        {"path": "", "method": "downloadBillingHistory", "params": []}
    ]
    assert download_call["updates"] == {}


def test_download_requires_login() -> None:
    """History downloads are refused before login."""

    client = PortalClient(FakeSession({}), "user@example.com", "secret")

    with pytest.raises(GNGAuthenticationError):
        asyncio_run(client.download_billing_history())


def test_login_page_without_password_form_raises() -> None:
    """A page that only has the name-and-SSN form cannot be used."""

    ssn_snapshot = _snapshot(
        name="csi::auth.home-login-form",
        snap_id="ssn-form",
        parent=["container", "csi-home-login"],
        data={"lastFourSSN": None},
    )
    page = (
        "<html><head>"
        '<meta name="csrf-token" content="csrf-test">'
        "</head><body>"
        f'<div wire:snapshot="{html.escape(ssn_snapshot, quote=True)}"></div>'
        "</body></html>"
    )

    with pytest.raises(GNGError):
        parse_login_page(page)


def test_parse_bill_page_reads_account_and_current_period() -> None:
    """My Bill exposes the account line and the current Billing Period."""

    snapshot = json.dumps(
        {
            "data": {
                "accountNumberLine": "Account #: 1234567-8901234",
                "addressLine": "1 Example Road",
                "greetingCustomerName": "Sample Customer",
                "summaryRows": [
                    [
                        [
                            {
                                "label": "Billing Period",
                                "amount": "10/26/26 – 11/24/26",
                                "tooltip": "",
                            },
                            {"s": "arr"},
                        ]
                    ],
                    {"s": "arr"},
                ],
            },
            "memo": {
                "id": "bill",
                "name": "csi::livewire.pages.my-bill.index",
            },
        },
        separators=(",", ":"),
    )
    page = (
        "<html><body>"
        f'<div wire:snapshot="{html.escape(snapshot, quote=True)}"></div>'
        "</body></html>"
    )

    context = parse_bill_page(page)

    assert context.account_number == "1234567-8901234"
    assert context.customer_name == "Sample Customer"
    assert context.address == "1 Example Road"
    assert context.period_start == date(2026, 10, 26)
    assert context.period_end == date(2026, 11, 24)


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


def json_module_dumps(body: dict) -> str:
    return json.dumps(body)
