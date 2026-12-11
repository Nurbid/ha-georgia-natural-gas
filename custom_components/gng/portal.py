"""Livewire client for the gng.com customer portal."""

from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import aiohttp

from .api import GNGAuthenticationError, GNGConnectionError, GNGError
from .portal_history import parse_period_range

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://gng.com"
PASSWORD_FORM = "csi::auth.csi-login-form"
PASSWORD_SLOT = "csi-password-login"
BILL_PAGE = "csi::livewire.pages.my-bill.index"

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_LIVEWIRE_HEADERS = {
    "Content-Type": "application/json",
    "X-Livewire": "",
    "User-Agent": _USER_AGENT,
}


class _WireParser(HTMLParser):
    """Collect the CSRF token and Livewire snapshots from a portal page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.csrf: str | None = None
        self.snapshots: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = dict(attrs)
        if tag.lower() == "meta" and attrs_map.get("name") == "csrf-token":
            content = attrs_map.get("content")
            if content:
                self.csrf = content
        snapshot = attrs_map.get("wire:snapshot")
        if snapshot:
            self.snapshots.append(snapshot)


@dataclass(frozen=True)
class LoginPage:
    """Password-login snapshot taken from the rendered login page."""

    csrf: str
    snapshot: str


@dataclass(frozen=True)
class PortalBillContext:
    """Account identity and the current service period from My Bill."""

    customer_name: str
    address: str
    account_number: str
    period_start: date
    period_end: date


_ACCOUNT_NUMBER = re.compile(r"Account\s*#:\s*(\S+)")


def _load_snapshot(raw: str) -> dict:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise GNGError("GNG returned an invalid Livewire snapshot.") from None
    if not isinstance(parsed, dict):
        raise GNGError("GNG returned an invalid Livewire snapshot.")
    return parsed


def _csrf_and_snapshots(html: str) -> tuple[str | None, list[str]]:
    parser = _WireParser()
    parser.feed(html)
    return parser.csrf, parser.snapshots


def parse_login_page(html: str) -> LoginPage:
    """Return the CSRF token and the password-form snapshot."""

    csrf, snapshots = _csrf_and_snapshots(html)
    if not csrf:
        raise GNGError("GNG login page is missing its CSRF token.")

    for raw in snapshots:
        memo = _load_snapshot(raw).get("memo") or {}
        parent = memo.get("parent") or []
        if memo.get("name") == PASSWORD_FORM and (
            isinstance(parent, list) and PASSWORD_SLOT in parent
        ):
            return LoginPage(csrf=csrf, snapshot=raw)

    raise GNGError("GNG login page is missing the password form.")


def _summary_amount(summary_rows: object, label: str) -> str:
    items = summary_rows
    if (
        isinstance(items, list)
        and len(items) == 2
        and isinstance(items[0], list)
        and isinstance(items[1], dict)
    ):
        items = items[0]
    if not isinstance(items, list):
        raise GNGError(f"GNG bill page is missing {label}.")
    for row in items:
        obj = row[0] if isinstance(row, list) and row else row
        if isinstance(obj, dict) and obj.get("label") == label:
            amount = obj.get("amount")
            if isinstance(amount, str) and amount.strip():
                return amount.strip()
    raise GNGError(f"GNG bill page is missing {label}.")


def parse_bill_page(html: str) -> PortalBillContext:
    """Read the account identity and current billing period from My Bill."""

    _csrf, snapshots = _csrf_and_snapshots(html)
    for raw in snapshots:
        snap = _load_snapshot(raw)
        memo = snap.get("memo") or {}
        if memo.get("name") != BILL_PAGE:
            continue
        data = snap.get("data") or {}
        if not isinstance(data, dict):
            continue
        match = _ACCOUNT_NUMBER.search(str(data.get("accountNumberLine") or ""))
        if match is None:
            raise GNGError("GNG bill page is missing the account number.")
        address = str(data.get("addressLine") or "").strip()
        customer_name = str(
            data.get("greetingCustomerName")
            or data.get("customerDisplayName")
            or ""
        ).strip()
        if not address or not customer_name:
            raise GNGError("GNG bill page is missing the account identity.")
        try:
            period_start, period_end = parse_period_range(
                _summary_amount(data.get("summaryRows"), "Billing Period")
            )
        except ValueError as err:
            raise GNGError(str(err)) from None
        return PortalBillContext(
            customer_name=customer_name,
            address=address,
            account_number=match.group(1),
            period_start=period_start,
            period_end=period_end,
        )
    raise GNGError("GNG bill page is missing billing history.")


def _snapshot_named(html: str, name: str) -> str:
    _csrf, snapshots = _csrf_and_snapshots(html)
    for raw in snapshots:
        memo = _load_snapshot(raw).get("memo") or {}
        if memo.get("name") == name:
            return raw
    raise GNGError(f"GNG page is missing the {name} component.")


def _call_body(
    csrf: str,
    snapshot: str,
    method: str,
    *,
    updates: dict | None = None,
    params: list | None = None,
) -> dict:
    return {
        "_token": csrf,
        "components": [
            {
                "snapshot": snapshot,
                "updates": updates or {},
                "calls": [
                    {
                        "path": "",
                        "method": method,
                        "params": params or [],
                    }
                ],
            }
        ],
    }


def _response_components(payload: dict) -> list[dict]:
    if not isinstance(payload, dict):
        raise GNGError("GNG returned an unexpected Livewire response.")
    components = payload.get("components")
    if not isinstance(components, list):
        raise GNGError("GNG returned an unexpected Livewire response.")
    return [item for item in components if isinstance(item, dict)]


def _effects(component: dict) -> dict:
    effects = component.get("effects") or {}
    if not isinstance(effects, dict):
        return {}
    return effects


def _redirect_target(payload: dict) -> str | None:
    for component in _response_components(payload):
        redirect = _effects(component).get("redirect")
        if isinstance(redirect, str) and redirect:
            return redirect
    return None


def _credentials_rejected(payload: dict) -> bool:
    for component in _response_components(payload):
        raw = component.get("snapshot")
        if not isinstance(raw, str):
            continue
        data = _load_snapshot(raw).get("data") or {}
        if isinstance(data, dict) and data.get("credentialsMismatch") is True:
            return True
    return False


def _replacement_snapshot(payload: dict) -> str | None:
    for component in _response_components(payload):
        raw = component.get("snapshot")
        if isinstance(raw, str) and raw:
            return raw
    return None


def _csv_from_update(payload: dict) -> str:
    for component in _response_components(payload):
        download = _effects(component).get("download")
        if not isinstance(download, dict):
            continue
        content_type = str(download.get("contentType") or "")
        if content_type and "text/csv" not in content_type.lower():
            raise GNGError(
                "Expected CSV but received unexpected content type: "
                f"{content_type}."
            )
        encoded = download.get("content")
        if not isinstance(encoded, str) or not encoded:
            raise GNGError("GNG returned an empty spreadsheet export.")
        try:
            text = base64.b64decode(encoded).decode("utf-8-sig")
        except (ValueError, UnicodeDecodeError):
            raise GNGError(
                "GNG returned spreadsheet data that could not be decoded."
            ) from None
        if not text.strip():
            raise GNGError("GNG returned an empty spreadsheet export.")
        return text
    raise GNGError("GNG did not return a spreadsheet export.")


class PortalClient:
    """Async client for password login and history downloads on gng.com."""

    def __init__(self, session, username: str, password: str) -> None:
        self.session = session
        self.username = username
        self.password = password
        self._csrf: str | None = None
        self._bill_snapshot: str | None = None
        self._bill_html: str | None = None
        self.authenticated = False

    async def login(self) -> None:
        """Authenticate with the password form and open My Bill."""

        self.authenticated = False
        self._bill_snapshot = None
        self._bill_html = None
        self._require_session()

        html, _ = await self._get("/my-gng?redirect=my-bill")
        page = parse_login_page(html)
        self._csrf = page.csrf
        result = await self._post(
            "/livewire/update",
            _call_body(
                page.csrf,
                page.snapshot,
                "login",
                updates={
                    "username": self.username,
                    "password": self.password,
                },
            ),
        )
        if _credentials_rejected(result):
            raise GNGAuthenticationError("GNG rejected the supplied credentials.")

        target = _redirect_target(result) or "/my-account/my-bill"
        bill_html, bill_path = await self._get(target)
        if urlparse(bill_path).path.rstrip("/") == "/my-gng":
            raise GNGAuthenticationError("GNG rejected the supplied credentials.")

        csrf, _snapshots = _csrf_and_snapshots(bill_html)
        if csrf:
            self._csrf = csrf
        self._bill_snapshot = _snapshot_named(bill_html, BILL_PAGE)
        self._bill_html = bill_html
        self.authenticated = True
        _LOGGER.info("Successfully authenticated with GNG.")

    def bill_context(self) -> PortalBillContext:
        """Return the account identity captured from My Bill after login."""

        if not self.authenticated or not self._bill_html:
            raise GNGAuthenticationError("Not authenticated with GNG.")
        return parse_bill_page(self._bill_html)

    async def download_billing_history(self) -> str:
        """Download billing-history.csv."""

        return await self._download("downloadBillingHistory")

    async def download_payment_history(self) -> str:
        """Download payment-history.csv."""

        return await self._download("downloadPaymentHistory")

    async def download_usage_history(self) -> str:
        """Download usage-history.csv."""

        return await self._download("downloadUsageHistory")

    async def _download(self, method: str) -> str:
        if not self.authenticated or not self._bill_snapshot or not self._csrf:
            raise GNGAuthenticationError("Not authenticated with GNG.")
        self._require_session()
        result = await self._post(
            "/livewire/update",
            _call_body(self._csrf, self._bill_snapshot, method),
        )
        replacement = _replacement_snapshot(result)
        if replacement:
            memo = _load_snapshot(replacement).get("memo") or {}
            if memo.get("name") == BILL_PAGE:
                self._bill_snapshot = replacement
        text = _csv_from_update(result)
        _LOGGER.info("Successfully downloaded GNG spreadsheet via %s.", method)
        return text

    def _require_session(self) -> None:
        if not self.session or self.session.closed:
            raise GNGConnectionError("HTTP session is not available.")

    async def _get(self, path: str) -> tuple[str, str]:
        url = urljoin(BASE_URL, path)
        try:
            async with self.session.get(
                url,
                headers={"User-Agent": _USER_AGENT},
            ) as response:
                final_path = getattr(response.url, "path", "") or urlparse(url).path
                if response.status != 200:
                    raise GNGConnectionError(
                        f"GNG page returned HTTP {response.status}."
                    )
                try:
                    return await response.text(), final_path
                except UnicodeDecodeError:
                    raise GNGError(
                        "GNG returned a page with an invalid text encoding."
                    ) from None
        except TimeoutError:
            raise GNGConnectionError("GNG page request timed out.") from None
        except aiohttp.ClientError as err:
            raise GNGConnectionError(
                f"Unable to retrieve GNG page: {type(err).__name__}."
            ) from None

    async def _post(self, path: str, body: dict) -> dict:
        url = urljoin(BASE_URL, path)
        try:
            async with self.session.post(
                url,
                json=body,
                headers=_LIVEWIRE_HEADERS,
            ) as response:
                if response.status == 419:
                    self.authenticated = False
                    raise GNGAuthenticationError("GNG session expired.")
                if response.status in (401, 403):
                    self.authenticated = False
                    raise GNGAuthenticationError(
                        f"GNG rejected the request (HTTP {response.status})."
                    )
                if response.status != 200:
                    raise GNGConnectionError(
                        f"GNG request failed (HTTP {response.status})."
                    )
                try:
                    payload = await response.json(content_type=None)
                except ValueError:
                    raise GNGError(
                        "GNG returned an invalid Livewire response."
                    ) from None
        except TimeoutError:
            raise GNGConnectionError("GNG request timed out.") from None
        except aiohttp.ClientError as err:
            raise GNGConnectionError(
                f"Unable to communicate with GNG: {type(err).__name__}."
            ) from None
        return payload
