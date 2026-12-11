"""Log in to gng.com with the password form and print history CSV headers.

Reads GNG_USERNAME and GNG_PASSWORD from the environment or a gitignored
.env in the repository root. Prints row counts and header lines only.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import ModuleType

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PACKAGE_NAME = "custom_components.gng"
package = ModuleType(PACKAGE_NAME)
package.__path__ = [str(ROOT / "custom_components" / "gng")]
sys.modules.setdefault(PACKAGE_NAME, package)

from custom_components.gng.portal import PortalClient, parse_login_page  # noqa: E402


def _load_env(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _summary(name: str, csv_text: str) -> None:
    lines = [line for line in csv_text.splitlines() if line.strip()]
    header = lines[0] if lines else "(empty)"
    print(f"{name}: {max(len(lines) - 1, 0)} rows")
    print(header)


async def _main() -> int:
    _load_env(ROOT / ".env")
    username = os.environ.get("GNG_USERNAME", "").strip()
    password = os.environ.get("GNG_PASSWORD", "")
    async with aiohttp.ClientSession(
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        }
    ) as session:
        if not username or not password:
            async with session.get("https://gng.com/my-gng") as response:
                html = await response.text()
                status = response.status
            page = parse_login_page(html)
            print(
                f"Password form parsed from HTTP {status}. "
                "Set GNG_USERNAME and GNG_PASSWORD in .env to post the login."
            )
            print(f"Snapshot length: {len(page.snapshot)}")
            return 2

        client = PortalClient(session, username, password)
        await client.login()
        print("Login succeeded.")
        _summary("billing-history.csv", await client.download_billing_history())
        _summary("payment-history.csv", await client.download_payment_history())
        _summary("usage-history.csv", await client.download_usage_history())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(_main()))
    except Exception as err:
        print(f"{type(err).__name__}: {err}", file=sys.stderr)
        raise SystemExit(1) from None
