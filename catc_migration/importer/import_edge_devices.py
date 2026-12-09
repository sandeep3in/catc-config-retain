"""
Assign, provision, and enable fabric edge devices on NEW CatC from cached export.

Example:
  py -m catc_migration.importer.import_edge_devices --hosts edge-1 edge-2
  py -m catc_migration.importer.import_edge_devices --skip-provision --hosts edge-1
"""

from __future__ import annotations

import argparse
import json
import sys
import time

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.utils import (
    as_dict,
    extract_task_id,
    find_fabric_site,
    find_site_by_hierarchy,
    wait_for_task,
)

DEFAULT_FABRIC_EXPORT = "exports/sanjose_fabric_devices_pre_delete.json"
DEFAULT_FABRIC_HIERARCHY = "Global/sanjose"
DEFAULT_ASSIGN_HIERARCHY = "Global/sanjose/BLD10"
DEFAULT_PROVISION_HIERARCHY = "Global/sanjose/BLD10"
DEFAULT_EDGE_ROLES = ["EDGE_NODE"]


def _maybe_wait(client, result, label: str) -> None:
    task_id = extract_task_id(result)
    if task_id:
        print(f"  waiting for task {task_id} ({label})...")
        wait_for_task(client, task_id)


def _device_by_hostname(client, hostname: str) -> dict:
    resp = as_dict(client.devices.get_device_list(hostname=hostname))
    items = resp.get("response") or []
    if not items:
        raise ValueError(f"Device {hostname!r} not found in inventory")
    return items[0]


def _load_edge_devices(path: str, hosts: set[str]) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        bundle = json.load(f)
    old = (bundle.get("clusters") or {}).get("OLD") or bundle
    devices = old.get("devices") or []
    by_host = {d.get("hostname"): d for d in devices if d.get("hostname")}
    selected: list[dict] = []
    for host in sorted(hosts):
        if host in by_host:
            selected.append(by_host[host])
        else:
            selected.append({"hostname": host, "deviceRoles": DEFAULT_EDGE_ROLES})
    return selected


def _assign_to_site(client, *, site_id: str, mgmt_ip: str, dry_run: bool) -> None:
    if dry_run:
        print(f"  [dry-run] assign device {mgmt_ip} to site {site_id}")
        return
    resp = client.sites.assign_devices_to_site(
        site_id=site_id,
        active_validation=False,
        payload={"device": [{"ip": mgmt_ip}]},
    )
    _maybe_wait(client, resp, f"assign {mgmt_ip}")


def _add_fabric_device(
    client,
    *,
    fabric_id: str,
    network_device_id: str,
    roles: list[str],
    dry_run: bool,
) -> None:
    payload = [
        {
            "fabricId": fabric_id,
            "networkDeviceId": network_device_id,
            "deviceRoles": roles,
        }
    ]
    if dry_run:
        print(f"  [dry-run] add_fabric_devices: {json.dumps(payload, indent=2)}")
        return
    resp = client.sda.add_fabric_devices(active_validation=False, payload=payload)
    _maybe_wait(client, resp, "add fabric edge device")


def _provision_device(
    client,
    *,
    mgmt_ip: str,
    hierarchy: str,
    dry_run: bool,
) -> None:
    if dry_run:
        print(f"  [dry-run] provision wired device {mgmt_ip}")
        return
    resp = client.sda.provision_wired_device(
        active_validation=False,
        deviceManagementIpAddress=mgmt_ip,
        siteNameHierarchy=hierarchy,
    )
    _maybe_wait(client, resp, f"provision {mgmt_ip}")


def import_edge_devices(
    client,
    *,
    edge_devices: list[dict],
    fabric_hierarchy: str = DEFAULT_FABRIC_HIERARCHY,
    assign_hierarchy: str | None = DEFAULT_ASSIGN_HIERARCHY,
    provision_hierarchy: str = DEFAULT_PROVISION_HIERARCHY,
    dry_run: bool = False,
    skip_assign: bool = False,
    skip_provision: bool = False,
) -> list[dict]:
    fabric = find_fabric_site(client, hierarchy=fabric_hierarchy)
    if not fabric:
        raise ValueError(f"Fabric site not found under {fabric_hierarchy}")
    fabric_id = fabric["id"]

    site_id: str | None = None
    if assign_hierarchy and not skip_assign:
        site = find_site_by_hierarchy(client, assign_hierarchy)
        if not site:
            raise ValueError(f"Assign site not found: {assign_hierarchy}")
        site_id = site["id"]

    results: list[dict] = []
    for cached in edge_devices:
        hostname = cached.get("hostname") or "?"
        roles = cached.get("deviceRoles") or DEFAULT_EDGE_ROLES
        row: dict = {"hostname": hostname, "deviceRoles": roles, "status": "pending"}
        results.append(row)

        print(f"\n=== {hostname} ===")
        try:
            dev = _device_by_hostname(client, hostname)
            mgmt = dev.get("managementIpAddress")
            nid = dev["id"]
            row["managementIpAddress"] = mgmt
            row["networkDeviceId"] = nid

            if site_id:
                print(f"  assign to site {assign_hierarchy}...")
                _assign_to_site(client, site_id=site_id, mgmt_ip=mgmt, dry_run=dry_run)
                time.sleep(2)

            if not skip_provision:
                print(f"  provision wired device at {provision_hierarchy}...")
                _provision_device(
                    client,
                    mgmt_ip=mgmt,
                    hierarchy=provision_hierarchy,
                    dry_run=dry_run,
                )
                time.sleep(1)

            print(f"  add fabric device roles {roles}...")
            _add_fabric_device(
                client,
                fabric_id=fabric_id,
                network_device_id=nid,
                roles=roles,
                dry_run=dry_run,
            )

            if not dry_run:
                try:
                    prov = as_dict(
                        client.sda.get_provisioned_wired_device(
                            device_management_ip_address=mgmt
                        )
                    )
                    row["provisionStatus"] = (prov.get("response") or prov).get("status")
                except Exception as exc:
                    row["provisionStatus"] = f"lookup: {exc}"

            row["status"] = "ok"
        except Exception as exc:
            row["status"] = "error"
            row["error"] = str(exc)
            print(f"  FAILED: {exc}", file=sys.stderr)

    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Assign, provision, and enable fabric edge devices from cache"
    )
    parser.add_argument(
        "-i",
        "--input",
        default=DEFAULT_FABRIC_EXPORT,
        help="Fabric devices snapshot JSON",
    )
    parser.add_argument(
        "--fabric-hierarchy",
        default=DEFAULT_FABRIC_HIERARCHY,
        help="SDA fabric site area (default: Global/sanjose)",
    )
    parser.add_argument(
        "--assign-hierarchy",
        default=DEFAULT_ASSIGN_HIERARCHY,
        help="Building/floor site for assignment (default: Global/sanjose/BLD10)",
    )
    parser.add_argument(
        "--provision-hierarchy",
        default=DEFAULT_PROVISION_HIERARCHY,
        help="Site for wired provision API (default: Global/sanjose/BLD10)",
    )
    parser.add_argument(
        "--hosts",
        nargs="+",
        default=["sand-fe1", "sand-fe2"],
        help="Edge device hostnames",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-assign", action="store_true")
    parser.add_argument("--skip-provision", action="store_true")
    parser.add_argument(
        "-o",
        "--report",
        default="exports/edge_devices_import.json",
    )
    args = parser.parse_args()

    hosts = set(args.hosts)
    edge_devices = _load_edge_devices(args.input, hosts)
    if not edge_devices:
        print(f"No devices matched {sorted(hosts)}", file=sys.stderr)
        return 1

    print(f"Connecting to NEW CatC — {len(edge_devices)} edge device(s)...")
    client = get_client(use_target=True)
    results = import_edge_devices(
        client,
        edge_devices=edge_devices,
        fabric_hierarchy=args.fabric_hierarchy,
        assign_hierarchy=None if args.skip_assign else args.assign_hierarchy,
        provision_hierarchy=args.provision_hierarchy,
        dry_run=args.dry_run,
        skip_assign=args.skip_assign,
        skip_provision=args.skip_provision,
    )

    with open(args.report, "w", encoding="utf-8") as f:
        json.dump({"results": results}, f, indent=2)

    ok = sum(1 for r in results if r.get("status") == "ok")
    fail = len(results) - ok
    print(f"\nDone: {ok} ok, {fail} failed. Report: {args.report}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
