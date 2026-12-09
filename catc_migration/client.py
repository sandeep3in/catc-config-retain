"""Catalyst Center API client helpers for source/target migration."""

from __future__ import annotations

import os
from typing import Any

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if not url.startswith("http"):
        url = "https://" + url
    return url


def get_client(
    *,
    prefix: str = "OLD",
    url: str | None = None,
    user: str | None = None,
    password: str | None = None,
    version: str | None = None,
    verify: bool | None = None,
    use_target: bool = False,
) -> Any:
    """
    Build CatalystCenterAPI.

    Env naming:
      OLD CatC (source): OLD_CATC_URL, OLD_CATC_USER, OLD_CATC_PASS, OLD_CATC_VER, OLD_CATC_VERIFY
      NEW CatC (target): NEW_CATC_URL, NEW_CATC_USER, NEW_CATC_PASS, NEW_CATC_VER, NEW_CATC_VERIFY

    ``prefix`` can be OLD/NEW or pass explicit url/user/password.
  """
    from catalystcentersdk import api

    if use_target:
        prefix = "NEW"

    p = prefix.upper()
    base_url = url or os.environ.get(f"{p}_CATC_URL")
    username = user or os.environ.get(f"{p}_CATC_USER")
    passwd = password or os.environ.get(f"{p}_CATC_PASS")
    ver = version or os.environ.get(f"{p}_CATC_VER", "2.3.7.9")
    # The installed SDK only ships 2.3.7.6, 2.3.7.9, and 3.1.3.0 clients.
    # 3.1.6 appliances use the 3.1.3.0 Intent API surface.
    ver = {"3.1.6": "3.1.3.0", "3.1.6.0": "3.1.3.0"}.get(ver.strip(), ver)

    if verify is None:
        verify = os.environ.get(f"{p}_CATC_VERIFY", "false").lower() == "true"
    else:
        verify = bool(verify)

    if not all([base_url, username, passwd]):
        raise ValueError(
            f"Set {p}_CATC_URL, {p}_CATC_USER, {p}_CATC_PASS "
            f"(or pass url/user/password to get_client)."
        )

    return api.CatalystCenterAPI(
        username=username,
        password=passwd,
        base_url=_normalize_url(base_url),
        version=ver.strip(),
        verify=verify,
    )
