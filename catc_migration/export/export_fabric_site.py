"""
Export SD-Access fabric site configuration from OLD Catalyst Center (source).

Uses catalystcentersdk against Intent API (tested with SDK version 2.3.7.9).

Example:
  py -m catc_migration.export.export_fabric_site --site-hierarchy Global/sanjose -o exports/sanjose_fabric.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.utils import (
    find_fabric_site,
    find_site_by_hierarchy,
    normalize_hierarchy,
    response_list,
)
from catc_migration.border_bgp import fetch_border_bgp_config, print_border_bgp_console


def _site_subtree(all_sites: list, root_hierarchy: str) -> list:
    prefix = root_hierarchy.rstrip("/") + "/"
    out = []
    for site in all_sites:
        path = (site.get("siteNameHierarchy") or "").strip()
        if path == root_hierarchy or path.startswith(prefix):
            out.append(site)
    return out


def _fetch_ipam_pools(session, site_id: str, pool_names: set[str]) -> list:
    pools: list = []
    seen: set[str] = set()
    try:
        for item in response_list(
            session.get("/dna/intent/api/v1/ipam/siteIpAddressPools", params={"siteId": site_id})
        ):
            name = item.get("name")
            if name and name in pool_names and name not in seen:
                pools.append(item)
                seen.add(name)
    except Exception:
        pass
    try:
        for item in response_list(
            session.get("/dna/intent/api/v1/reserve-ip-subpool", params={"siteId": site_id})
        ):
            name = item.get("groupName") or (item.get("ipPools") or [{}])[0].get("ipPoolName")
            if name and name in pool_names and name not in seen:
                pools.append(item)
                seen.add(name)
    except Exception:
        pass
    return pools


def export_fabric_site(client, site_hierarchy: str) -> dict:
    sda = client.sda
    session = client._session

    site = find_site_by_hierarchy(client, site_hierarchy)
    if not site:
        raise ValueError(f"Site hierarchy not found on source: {site_hierarchy}")

    fabric_site = find_fabric_site(client, site_id=site["id"], hierarchy=site_hierarchy)
    if not fabric_site:
        raise ValueError(f"No fabric site assigned to {site_hierarchy} on source CatC")

    fabric_id = fabric_site["id"]
    all_sites = response_list(client.sites.get_site())
    site_subtree = _site_subtree(all_sites, site_hierarchy)

    layer3_vns = response_list(sda.get_layer3_virtual_networks(fabric_id=fabric_id))
    layer2_vns = response_list(sda.get_layer2_virtual_networks(fabric_id=fabric_id))
    auth_profiles = response_list(sda.get_authentication_profiles(fabric_id=fabric_id))
    anycast_gateways = response_list(sda.get_anycast_gateways(fabric_id=fabric_id))
    multicast = response_list(sda.get_multicast(fabric_id=fabric_id))
    multicast_vns = response_list(sda.get_multicast_virtual_networks(fabric_id=fabric_id))
    transit_networks = response_list(sda.get_transit_networks(site_name_hierarchy=site_hierarchy))
    fabric_devices = response_list(sda.get_fabric_devices(fabric_id=fabric_id))
    fabric_zones = response_list(sda.get_fabric_zones(fabric_id=fabric_id))
    provisioned_devices = response_list(sda.get_provisioned_devices(fabric_id=fabric_id))
    port_assignments = response_list(sda.get_port_assignments(fabric_id=fabric_id))
    l3_handoffs_ip = response_list(
        sda.get_fabric_devices_layer3_handoffs_with_ip_transit(fabric_id=fabric_id)
    )
    l3_handoffs_sda = response_list(
        sda.get_fabric_devices_layer3_handoffs_with_sda_transit(fabric_id=fabric_id)
    )
    l2_handoffs = response_list(sda.get_fabric_devices_layer2_handoffs(fabric_id=fabric_id))

    vn_summary = None
    try:
        vn_summary = response_list(sda.get_virtual_network_summary(site_name_hierarchy=site_hierarchy))
    except Exception:
        vn_summary = []

    pool_names = {
        g.get("ipPoolName")
        for g in anycast_gateways
        if g.get("ipPoolName")
    }
    ip_pools = _fetch_ipam_pools(session, site["id"], pool_names)

    telemetry = None
    try:
        telemetry = client.network_settings.retrieve_telemetry_settings_for_a_site(
            id=site["id"], inherited=True
        )
    except Exception:
        telemetry = None

    border_bgp = fetch_border_bgp_config(
        client, fabric_id=fabric_id, site_hierarchy=site_hierarchy
    )

    return {
        "format_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_appliance": getattr(client, "base_url", ""),
        "site_hierarchy": site_hierarchy,
        "source_site_id": site["id"],
        "source_fabric_id": fabric_id,
        "fabric_site": fabric_site,
        "site_subtree": site_subtree,
        "layer3_virtual_networks": layer3_vns,
        "layer2_virtual_networks": layer2_vns,
        "virtual_network_summary": vn_summary,
        "authentication_profiles": auth_profiles,
        "anycast_gateways": anycast_gateways,
        "multicast": multicast,
        "multicast_virtual_networks": multicast_vns,
        "transit_networks": transit_networks,
        "fabric_devices": fabric_devices,
        "fabric_zones": fabric_zones,
        "provisioned_devices": provisioned_devices,
        "port_assignments": port_assignments,
        "layer3_handoffs_ip_transit": l3_handoffs_ip,
        "layer3_handoffs_sda_transit": l3_handoffs_sda,
        "layer2_handoffs": l2_handoffs,
        "referenced_ip_pools": ip_pools,
        "telemetry_settings": telemetry,
        "border_bgp": border_bgp,
        "notes": [
            "Device UUIDs and networkDeviceId values are cluster-specific.",
            "Import skips device provisioning unless --include-devices is used.",
            "Ensure IP pools in referenced_ip_pools exist on target before anycast import.",
            "border_bgp contains per-border-node BGP sessions for reuse on target.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Export fabric site config from OLD CatC")
    parser.add_argument("--site-name", help="Short site name, e.g. sanjose (maps to Global/sanjose)")
    parser.add_argument("--site-hierarchy", help="Full hierarchy, e.g. Global/sanjose")
    parser.add_argument(
        "-o",
        "--output",
        default="exports/sanjose_fabric.json",
        help="Output JSON path",
    )
    parser.add_argument(
        "--no-bgp-print",
        action="store_true",
        help="Do not print border BGP summary to console after export",
    )
    args = parser.parse_args()

    try:
        hierarchy = normalize_hierarchy(args.site_name, args.site_hierarchy)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(f"Connecting to OLD CatC and exporting fabric site {hierarchy}...")
    try:
        client = get_client(prefix="OLD")
        bundle = export_fabric_site(client, hierarchy)
    except Exception as exc:
        print("Export failed:", exc, file=sys.stderr)
        return 1

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(bundle, f, indent=2)

    # Also save border BGP as a standalone file for reuse
    from pathlib import Path

    out = Path(args.output)
    bgp_path = out.parent / (out.stem + "_border_bgp.json")
    with open(bgp_path, "w", encoding="utf-8") as f:
        json.dump(bundle.get("border_bgp") or {}, f, indent=2)

    print(f"Wrote {args.output}")
    print(f"Wrote {bgp_path}")
    print(
        f"  L3 VNs: {len(bundle['layer3_virtual_networks'])}, "
        f"L2 VNs: {len(bundle['layer2_virtual_networks'])}, "
        f"anycast: {len(bundle['anycast_gateways'])}, "
        f"IP pools: {len(bundle['referenced_ip_pools'])}, "
        f"border nodes: {len((bundle.get('border_bgp') or {}).get('border_nodes') or [])}"
    )
    if not args.no_bgp_print and bundle.get("border_bgp"):
        print_border_bgp_console(bundle["border_bgp"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
