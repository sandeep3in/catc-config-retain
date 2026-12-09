"""
Step 1. Read configuration from OLD Catalyst Center and keep it as JSON.

Nothing is written to the new cluster. Passwords are not stored in the JSON.

Example:
  py -m catc_migration.collect --out snapshots/old-catc
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.export.export_discoveries import (
    _credential_name_map,
    enrich_with_credential_names,
    fetch_all_discoveries,
)
from catc_migration.export.export_fabric_site import export_fabric_site
from catc_migration.migrate.migrate_ip_pools import _pages, _site_maps
from catc_migration.migrate.migrate_site_hierarchy import site_payload
from catc_migration.utils import response_list


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    print(f"  saved {path}")


def _fabric_file(hierarchy: str) -> str:
    safe = hierarchy.strip().strip("/").replace("\\", "/").replace("/", "__")
    return f"fabrics/{safe}.json"


def collect_sites(client) -> dict:
    sites = response_list(client.sites.get_site())
    payloads = []
    for site in sites:
        body = site_payload(site)
        if body:
            payloads.append({"hierarchy": site.get("siteNameHierarchy"), "payload": body})
    payloads.sort(key=lambda item: (item["hierarchy"].count("/"), item["hierarchy"]))
    return {
        "format_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "site_count": len(sites),
        "create_count": len(payloads),
        "sites": payloads,
    }


def collect_ip_pools(client) -> dict:
    by_id, _ = _site_maps(client)
    globals_ = _pages(client.network_settings.retrieves_global_ip_address_pools)
    subpools = _pages(client.network_settings.retrieves_ip_address_subpools)
    records = []
    for pool in subpools:
        records.append(
            {
                "name": pool.get("name"),
                "poolType": pool.get("poolType") or "Generic",
                "siteHierarchy": by_id.get(pool.get("siteId")),
                "siteName": pool.get("siteName"),
                "ipV4AddressSpace": pool.get("ipV4AddressSpace"),
                "ipV6AddressSpace": pool.get("ipV6AddressSpace"),
            }
        )
    return {
        "format_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "global_pool_count": len(globals_),
        "site_pool_count": len(records),
        "global_pools": globals_,
        "site_pools": records,
    }


def collect_discoveries(client) -> dict:
    records = fetch_all_discoveries(client)
    cred_map = _credential_name_map(client)
    enrich_with_credential_names(records, cred_map)
    return {
        "format_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "discovery_count": len(records),
        "global_credential_id_to_name": cred_map,
        "discoveries": records,
    }


def _fabric_hierarchies(client, requested: list[str]) -> list[str]:
    if requested:
        return requested
    sites = response_list(client.sites.get_site())
    id_to_path = {}
    for site in sites:
        sid = site.get("id")
        path = site.get("siteNameHierarchy") or site.get("nameHierarchy")
        if sid and path:
            id_to_path[sid] = path
    found: list[str] = []
    for fabric in response_list(client.sda.get_fabric_sites()):
        path = id_to_path.get(fabric.get("siteId"))
        if path and path not in found:
            found.append(path)
    found.sort()
    return found


def collect_wireless(client, profile_name: str) -> dict:
    prof = response_list(client.wireless.get_wireless_profile(profile_name=profile_name))
    if not prof:
        raise ValueError(f"Wireless profile {profile_name!r} was not found")
    ssid_names = []
    for item in prof:
        details = item.get("profileDetails") or item
        for ssid in details.get("ssidDetails") or []:
            if ssid.get("name"):
                ssid_names.append(ssid["name"])
    ssids: dict = {}
    for name in ssid_names:
        items = response_list(client.wireless.get_enterprise_ssid(ssid_name=name))
        if items:
            ssids[name] = items[0] if len(items) == 1 else items
        else:
            print(f"  warning: enterprise SSID {name!r} was not found", file=sys.stderr)
    return {
        "format_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "profile_name": profile_name,
        "profile_list": prof,
        "ssids": ssids,
    }


def _listed_wireless_profiles(client) -> list[str]:
    try:
        items = response_list(client.wireless.get_wireless_profile())
    except Exception as exc:
        print(f"Could not list wireless profiles ({exc}).")
        print("Re-run with --wireless-profile <name> to keep specific profiles.")
        return []
    names: list[str] = []
    for item in items:
        details = item.get("profileDetails") or item
        name = (
            details.get("wirelessProfileName")
            or details.get("name")
            or item.get("wirelessProfileName")
        )
        if name and name not in names:
            names.append(name)
    return names


def collect_config(
    out_dir: Path,
    *,
    site_hierarchies: list[str],
    wireless_profiles: list[str],
) -> int:
    print("Connecting to OLD CatC...")
    client = get_client(prefix="OLD")
    out_dir.mkdir(parents=True, exist_ok=True)
    failures = 0

    print("Reading site hierarchy...")
    sites = collect_sites(client)
    _write(out_dir / "sites.json", sites)
    print(f"  {sites['create_count']} site path(s)")

    print("Reading IP pools...")
    pools = collect_ip_pools(client)
    _write(out_dir / "ip_pools.json", pools)
    print(
        f"  {pools['global_pool_count']} global pool(s), "
        f"{pools['site_pool_count']} site reservation(s)"
    )

    print("Reading discovery jobs...")
    discoveries = collect_discoveries(client)
    _write(out_dir / "discoveries.json", discoveries)
    print(f"  {discoveries['discovery_count']} discovery job(s); passwords removed")

    print("Reading fabric sites...")
    fabric_files: list[str] = []
    try:
        hierarchies = _fabric_hierarchies(client, site_hierarchies)
    except Exception as exc:
        print(f"  FAILED to list fabric sites: {exc}", file=sys.stderr)
        hierarchies = []
        failures += 1
    if not hierarchies:
        print("  no fabric sites selected")
    for hierarchy in hierarchies:
        print(f"  {hierarchy}")
        try:
            bundle = export_fabric_site(client, hierarchy)
        except Exception as exc:
            print(f"  FAILED {hierarchy}: {exc}", file=sys.stderr)
            failures += 1
            continue
        relative = _fabric_file(hierarchy)
        _write(out_dir / relative, bundle)
        fabric_files.append(relative)

    print("Reading wireless profiles...")
    profile_names = wireless_profiles or _listed_wireless_profiles(client)
    wireless_files: list[str] = []
    for name in profile_names:
        print(f"  {name}")
        try:
            bundle = collect_wireless(client, name)
        except Exception as exc:
            print(f"  FAILED {name}: {exc}", file=sys.stderr)
            failures += 1
            continue
        relative = f"wireless/{name}.json"
        _write(out_dir / relative, bundle)
        wireless_files.append(relative)
        print(f"    {len(bundle['ssids'])} SSID(s)")

    manifest = {
        "format_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "description": "Retained Catalyst Center configuration. Step 2 reads only these files.",
        "files": {
            "sites": "sites.json",
            "ip_pools": "ip_pools.json",
            "discoveries": "discoveries.json",
            "fabrics": fabric_files,
            "wireless": wireless_files,
        },
    }
    _write(out_dir / "manifest.json", manifest)
    print(f"Snapshot kept in {out_dir}")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Step 1: read OLD Catalyst Center and store the configuration as JSON"
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Folder that will hold the JSON snapshot, for example snapshots/old-catc",
    )
    parser.add_argument(
        "--site-hierarchy",
        action="append",
        default=[],
        help="Fabric site to keep, for example Global/sanjose. Repeat for more than one. "
        "Omit to keep every fabric site.",
    )
    parser.add_argument(
        "--wireless-profile",
        action="append",
        default=[],
        help="Wireless profile name to keep. Repeat for more than one. "
        "Omit to keep every profile the cluster will list.",
    )
    args = parser.parse_args()
    try:
        return collect_config(
            Path(args.out),
            site_hierarchies=args.site_hierarchy,
            wireless_profiles=args.wireless_profile,
        )
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
