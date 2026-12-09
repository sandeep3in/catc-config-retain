"""
Enable border fabric devices on NEW CatC from cached export (border BGP + fabric).

Example:
  py -m catc_migration.importer.import_border_devices
  py -m catc_migration.importer.import_border_devices --hosts border-1 border-2 --dry-run
  py -m catc_migration.importer.import_border_devices --provision
"""

from __future__ import annotations

import argparse
import copy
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
    response_list,
    wait_for_task,
)

DEFAULT_BGP_EXPORT = "exports/sanjose_border_bgp.json"
DEFAULT_FABRIC_HIERARCHY = "Global/sanjose"
DEFAULT_ASSIGN_HIERARCHY = "Global/sanjose/BLD10"
DEFAULT_PROVISION_HIERARCHY = "Global/sanjose/BLD10"


def _normalize_border_settings(bds: dict | None) -> dict | None:
    """CatC rejects borderPriority > 9 and prependAutonomousSystemCount of 0."""
    if not bds:
        return bds
    out = copy.deepcopy(bds)
    l3 = out.setdefault("layer3Settings", {})
    if l3.get("borderPriority", 10) >= 10:
        l3["borderPriority"] = 9
    if l3.get("prependAutonomousSystemCount", 0) == 0:
        l3.pop("prependAutonomousSystemCount", None)
    return out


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


def _transit_name_to_id(client, fabric_id: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for t in response_list(client.sda.get_transit_networks(fabric_id=fabric_id)):
        name = t.get("name")
        tid = t.get("id")
        if name and tid:
            mapping[name] = tid
    return mapping


def _load_border_nodes(path: str, hosts: set[str] | None) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        bundle = json.load(f)
    nodes = bundle.get("border_nodes") or []
    if hosts:
        nodes = [n for n in nodes if (n.get("bgpGlobal") or {}).get("hostname") in hosts]
    return nodes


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
    node: dict,
    dry_run: bool,
) -> None:
    g = node.get("bgpGlobal") or {}
    bds = _normalize_border_settings(g.get("borderDeviceSettings"))
    roles = g.get("deviceRoles") or [
        "BORDER_NODE",
        "CONTROL_PLANE_NODE",
        "EDGE_NODE",
    ]
    payload = [
        {
            "fabricId": fabric_id,
            "networkDeviceId": network_device_id,
            "deviceRoles": roles,
            "borderDeviceSettings": bds,
        }
    ]
    if dry_run:
        print(f"  [dry-run] add_fabric_devices: {json.dumps(payload, indent=2)}")
        return
    resp = client.sda.add_fabric_devices(active_validation=False, payload=payload)
    _maybe_wait(client, resp, "add fabric device")


def _add_l3_handoffs(
    client,
    *,
    fabric_id: str,
    network_device_id: str,
    sessions: list[dict],
    transit_map: dict[str, str],
    dry_run: bool,
) -> None:
    payloads: list[dict] = []
    for sess in sessions:
        tname = sess.get("transitNetworkName")
        tid = transit_map.get(tname) if tname else sess.get("transitNetworkId")
        if not tid:
            raise ValueError(f"Transit network not found on target: {tname!r}")
        payloads.append(
            {
                "fabricId": fabric_id,
                "networkDeviceId": network_device_id,
                "interfaceName": sess.get("interfaceName"),
                "virtualNetworkName": sess.get("virtualNetworkName"),
                "vlanId": sess.get("vlanId"),
                "localIpAddress": sess.get("localIpAddress"),
                "remoteIpAddress": sess.get("remoteIpAddress"),
                "tcpMssAdjustment": sess.get("tcpMssAdjustment") or 0,
                "transitNetworkId": tid,
            }
        )
    if not payloads:
        print("  (no L3 handoffs in cache)")
        return
    if dry_run:
        print(f"  [dry-run] add L3 handoffs ({len(payloads)})")
        return
    resp = client.sda.add_fabric_devices_layer3_handoffs_with_ip_transit(
        active_validation=False, payload=payloads
    )
    _maybe_wait(client, resp, "L3 handoffs")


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


def import_border_devices(
    client,
    *,
    border_nodes: list[dict],
    fabric_hierarchy: str = DEFAULT_FABRIC_HIERARCHY,
    assign_hierarchy: str | None = DEFAULT_ASSIGN_HIERARCHY,
    provision_hierarchy: str = DEFAULT_PROVISION_HIERARCHY,
    dry_run: bool = False,
    provision: bool = False,
    skip_assign: bool = False,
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
    transit_map = _transit_name_to_id(client, fabric_id)

    results: list[dict] = []
    for node in border_nodes:
        g = node.get("bgpGlobal") or {}
        hostname = g.get("hostname") or "?"
        mgmt = g.get("managementIpAddress")
        sessions = node.get("bgpSessions") or []
        row: dict = {"hostname": hostname, "status": "pending"}
        results.append(row)

        print(f"\n=== {hostname} ({mgmt}) ===")
        try:
            dev = _device_by_hostname(client, hostname)
            nid = dev["id"]
            row["networkDeviceId"] = nid

            if site_id:
                print(f"  assign to site {assign_hierarchy}...")
                _assign_to_site(client, site_id=site_id, mgmt_ip=mgmt, dry_run=dry_run)
                time.sleep(1)
            else:
                print("  (skip site assignment)")

            print("  add fabric device (border/control/edge)...")
            _add_fabric_device(
                client,
                fabric_id=fabric_id,
                network_device_id=nid,
                node=node,
                dry_run=dry_run,
            )
            time.sleep(1)

            print(f"  add {len(sessions)} L3 handoff(s)...")
            _add_l3_handoffs(
                client,
                fabric_id=fabric_id,
                network_device_id=nid,
                sessions=sessions,
                transit_map=transit_map,
                dry_run=dry_run,
            )

            if provision:
                print("  provision wired device...")
                _provision_device(
                    client,
                    mgmt_ip=mgmt,
                    hierarchy=provision_hierarchy,
                    dry_run=dry_run,
                )

            row["status"] = "ok"
            row["handoffs"] = len(sessions)
        except Exception as exc:
            row["status"] = "error"
            row["error"] = str(exc)
            print(f"  FAILED: {exc}", file=sys.stderr)

    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Enable border devices on NEW CatC from cached export"
    )
    parser.add_argument(
        "-i",
        "--input",
        default=DEFAULT_BGP_EXPORT,
        help="Border BGP export JSON",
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
        "--skip-assign",
        action="store_true",
        help="Skip site assignment (devices already assigned)",
    )
    parser.add_argument(
        "--provision-hierarchy",
        default=DEFAULT_PROVISION_HIERARCHY,
        help="Site for wired provision API (default: Global/sanjose/BLD10)",
    )
    parser.add_argument(
        "--hosts",
        nargs="+",
        default=["sand-br-1", "sand-br-2"],
        help="Border hostnames to import",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--provision",
        action="store_true",
        help="Push SDA provisioning to devices after fabric role/handoff setup",
    )
    parser.add_argument(
        "-o",
        "--report",
        default="exports/border_devices_import.json",
    )
    args = parser.parse_args()

    hosts = set(args.hosts)
    border_nodes = _load_border_nodes(args.input, hosts)
    if not border_nodes:
        print(f"No border nodes matched {sorted(hosts)} in {args.input}", file=sys.stderr)
        return 1

    print(f"Connecting to NEW CatC — {len(border_nodes)} border device(s)...")
    client = get_client(use_target=True)
    results = import_border_devices(
        client,
        border_nodes=border_nodes,
        fabric_hierarchy=args.fabric_hierarchy,
        assign_hierarchy=None if args.skip_assign else args.assign_hierarchy,
        provision_hierarchy=args.provision_hierarchy,
        dry_run=args.dry_run,
        provision=args.provision,
        skip_assign=args.skip_assign,
    )

    with open(args.report, "w", encoding="utf-8") as f:
        json.dump({"results": results}, f, indent=2)

    ok = sum(1 for r in results if r.get("status") == "ok")
    fail = len(results) - ok
    print(f"\nDone: {ok} ok, {fail} failed. Report: {args.report}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
