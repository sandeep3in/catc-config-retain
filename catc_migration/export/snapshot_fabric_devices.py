"""
Snapshot SDA fabric devices and roles before manual fabric deletion.

Exports fabric site metadata, per-device roles, hostnames, and provisioned devices
to JSON and prints a summary table on the console.

Examples:
  py -m catc_migration.export.snapshot_fabric_devices --site-name sanjose
  py -m catc_migration.export.snapshot_fabric_devices --site-hierarchy Global/sanjose --cluster old -o exports/pre_delete_devices_old.json
  py -m catc_migration.export.snapshot_fabric_devices --cluster both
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
    as_dict,
    find_fabric_site,
    find_site_by_hierarchy,
    normalize_hierarchy,
    response_list,
)


def _enrich_device(client, fabric_device: dict) -> dict:
    """Attach hostname, management IP, serial from inventory."""
    nid = fabric_device.get("networkDeviceId")
    inv: dict = {}
    if nid:
        try:
            items = response_list(
                client._session.get(
                    "/dna/intent/api/v1/network-device", params={"id": nid}
                )
            )
            if items:
                inv = items[0]
        except Exception:
            pass

    return {
        "fabricDeviceId": fabric_device.get("id"),
        "networkDeviceId": nid,
        "hostname": inv.get("hostname") or inv.get("name"),
        "managementIpAddress": inv.get("managementIpAddress"),
        "serialNumber": inv.get("serialNumber"),
        "platformId": inv.get("platformId"),
        "softwareVersion": inv.get("softwareVersion"),
        "reachabilityStatus": inv.get("reachabilityStatus"),
        "deviceRoles": fabric_device.get("deviceRoles") or [],
        "borderDeviceSettings": fabric_device.get("borderDeviceSettings"),
        "controlPlaneDeviceSettings": fabric_device.get("controlPlaneDeviceSettings"),
        "edgeDeviceSettings": fabric_device.get("edgeDeviceSettings"),
        "wirelessDeviceSettings": fabric_device.get("wirelessDeviceSettings"),
        "fabricDeviceRecord": fabric_device,
    }


def fetch_fabric_devices_snapshot(
    client,
    *,
    site_hierarchy: str,
) -> dict:
    sda = client.sda
    site = find_site_by_hierarchy(client, site_hierarchy)
    if not site:
        raise ValueError(f"Site not found: {site_hierarchy}")

    fabric_site = find_fabric_site(client, site_id=site["id"], hierarchy=site_hierarchy)
    fabric_id = fabric_site.get("id") if fabric_site else None

    fabric_devices_raw: list = []
    if fabric_id:
        fabric_devices_raw = response_list(sda.get_fabric_devices(fabric_id=fabric_id))

    devices = [_enrich_device(client, d) for d in fabric_devices_raw]

    provisioned: list = []
    if fabric_id:
        try:
            provisioned = response_list(sda.get_provisioned_devices(fabric_id=fabric_id))
        except Exception:
            provisioned = []

    # Optional: device roles API per management IP (border/control/edge detail)
    device_roles_detail: list = []
    for d in devices:
        mgmt = d.get("managementIpAddress")
        if not mgmt:
            continue
        try:
            role_info = as_dict(
                sda.get_device_role_in_sda_fabric(device_management_ip_address=mgmt)
            )
            if role_info:
                device_roles_detail.append(
                    {
                        "hostname": d.get("hostname"),
                        "managementIpAddress": mgmt,
                        "deviceRole": role_info,
                    }
                )
        except Exception:
            pass

    return {
        "snapshot_type": "fabric_devices_and_roles",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "catalyst_center": getattr(client, "base_url", ""),
        "site_hierarchy": site_hierarchy,
        "site_id": site.get("id"),
        "site_name": site.get("name"),
        "fabric_site": fabric_site,
        "fabric_id": fabric_id,
        "device_count": len(devices),
        "devices": devices,
        "provisioned_devices": provisioned,
        "device_roles_detail": device_roles_detail,
    }


def print_snapshot_console(snapshot: dict) -> None:
    cluster = snapshot.get("catalyst_center", "?")
    print("")
    print("=" * 80)
    print("Fabric devices & roles snapshot (save before fabric delete)")
    print("=" * 80)
    print(f"  CatC:     {cluster}")
    print(f"  Site:     {snapshot.get('site_hierarchy')}")
    print(f"  Fabric:   {snapshot.get('fabric_id') or '(none)'}")
    fs = snapshot.get("fabric_site") or {}
    if fs:
        print(f"  Auth:     {fs.get('authenticationProfileName')}")
        print(f"  PubSub:   {fs.get('isPubSubEnabled')}")
    print(f"  Captured: {snapshot.get('captured_at')}")
    print(f"  Devices:  {snapshot.get('device_count', 0)}")
    print("-" * 80)

    devices = snapshot.get("devices") or []
    if not devices:
        print("  (no fabric devices assigned to this fabric site)")
    else:
        print(f"{'Hostname':<16} {'Mgmt IP':<16} {'Serial':<14} {'Roles'}")
        print("-" * 80)
        for d in devices:
            roles = ", ".join(d.get("deviceRoles") or []) or "-"
            print(
                f"{(d.get('hostname') or '?'):<16} "
                f"{(d.get('managementIpAddress') or '-'):<16} "
                f"{(d.get('serialNumber') or '-'):<14} "
                f"{roles}"
            )
            bds = d.get("borderDeviceSettings")
            if bds:
                l3 = (bds.get("layer3Settings") or {})
                print(
                    f"    border: local AS {l3.get('localAutonomousSystemNumber')}, "
                    f"priority {l3.get('borderPriority')}, "
                    f"defaultExit={l3.get('isDefaultExit')}"
                )

    prov = snapshot.get("provisioned_devices") or []
    if prov:
        print("-" * 80)
        print(f"Provisioned device records: {len(prov)}")
        for p in prov[:15]:
            print(f"  siteId={p.get('siteId')} networkDeviceId={p.get('networkDeviceId')}")
        if len(prov) > 15:
            print(f"  ... and {len(prov) - 15} more (see JSON)")

    print("=" * 80)
    print("")


def run_snapshot(
    *,
    site_hierarchy: str,
    cluster: str,
    output_path: str | None,
    print_console: bool = True,
) -> dict:
    clusters = []
    if cluster in ("old", "both"):
        clusters.append(("OLD", get_client(prefix="OLD")))
    if cluster in ("new", "both"):
        clusters.append(("NEW", get_client(prefix="NEW", use_target=True)))

    if len(clusters) == 1:
        _label, client = clusters[0]
        snap = fetch_fabric_devices_snapshot(client, site_hierarchy=site_hierarchy)
        if output_path:
            with open(output_path, "w", encoding="utf-8") as f:
                json.dump(snap, f, indent=2)
        if print_console:
            print_snapshot_console(snap)
            if output_path:
                print(f"Saved: {output_path}")
        return snap

    bundle = {
        "snapshot_type": "fabric_devices_and_roles_multi",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "site_hierarchy": site_hierarchy,
        "clusters": {},
    }
    for label, client in clusters:
        try:
            bundle["clusters"][label] = fetch_fabric_devices_snapshot(
                client, site_hierarchy=site_hierarchy
            )
        except Exception as exc:
            bundle["clusters"][label] = {"error": str(exc)}

    if output_path:
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(bundle, f, indent=2)

    if print_console:
        for label, snap in bundle["clusters"].items():
            if snap.get("error"):
                print(f"\n### {label} CatC ERROR: {snap['error']}")
            else:
                print(f"\n### {label} CatC")
                print_snapshot_console(snap)
        if output_path:
            print(f"Saved: {output_path}")

    return bundle


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Snapshot fabric devices and roles before deleting fabric site"
    )
    parser.add_argument("--site-name", help="Site name under Global/, e.g. sanjose")
    parser.add_argument("--site-hierarchy", help="Full hierarchy, e.g. Global/sanjose")
    parser.add_argument(
        "-o",
        "--output",
        help="Output JSON path (default: exports/<site>_fabric_devices_<cluster>_<timestamp>.json)",
    )
    parser.add_argument(
        "--cluster",
        choices=("old", "new", "both"),
        default="old",
        help="Which CatC to snapshot (default: old — has provisioned devices)",
    )
    parser.add_argument("--no-print", action="store_true", help="JSON only, no console table")
    args = parser.parse_args()

    try:
        hierarchy = normalize_hierarchy(args.site_name, args.site_hierarchy)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    site_slug = hierarchy.split("/")[-1]
    out = args.output or f"exports/{site_slug}_fabric_devices_{args.cluster}_{ts}.json"

    try:
        run_snapshot(
            site_hierarchy=hierarchy,
            cluster=args.cluster,
            output_path=out,
            print_console=not args.no_print,
        )
    except Exception as exc:
        print("Snapshot failed:", exc, file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
