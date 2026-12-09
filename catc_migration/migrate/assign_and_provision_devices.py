"""
Assign devices to a site on NEW CatC and run SDA wired provisioning.

Example:
  py -m catc_migration.migrate.assign_and_provision_devices --hosts border-1 border-2
  py -m catc_migration.migrate.assign_and_provision_devices --site-hierarchy Global/sanjose --hosts border-1 border-2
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
from catc_migration.utils import as_dict, extract_task_id, find_site_by_hierarchy, wait_for_task

DEFAULT_FABRIC_HIERARCHY = "Global/sanjose"
DEFAULT_ASSIGN_HIERARCHY = "Global/sanjose/BLD10"
DEFAULT_PROVISION_HIERARCHY = "Global/sanjose/BLD10"


def _device(client, hostname: str) -> dict:
    items = as_dict(client.devices.get_device_list(hostname=hostname)).get("response") or []
    if not items:
        raise ValueError(f"Device {hostname!r} not in inventory")
    return items[0]


def _wait_execution(client, execution_id: str, *, timeout: int = 300) -> dict:
    session = client._session
    deadline = time.time() + timeout
    last: dict = {}
    url = f"/dna/intent/api/v1/dnacaap/management/execution-status/{execution_id}"
    while time.time() < deadline:
        last = as_dict(session.get(url))
        status = (last.get("response") or last).get("status") or last.get("status")
        if status in ("SUCCESS", "COMPLETED", "COMPLETE"):
            return last
        if status in ("FAILED", "FAILURE", "ERROR"):
            raise RuntimeError(f"Execution {execution_id} failed: {json.dumps(last, default=str)[:600]}")
        time.sleep(3)
    raise TimeoutError(f"Execution {execution_id} timed out: {json.dumps(last, default=str)[:600]}")


def assign_device(client, *, site_id: str, mgmt_ip: str, dry_run: bool) -> None:
    if dry_run:
        print(f"  [dry-run] assign {mgmt_ip} -> site {site_id}")
        return
    resp = as_dict(
        client.sites.assign_devices_to_site(
            site_id=site_id,
            active_validation=False,
            payload={"device": [{"ip": mgmt_ip}]},
        )
    )
    exec_id = resp.get("executionId") or extract_task_id(resp)
    if exec_id:
        print(f"  waiting for site assignment ({exec_id})...")
        try:
            _wait_execution(client, exec_id)
        except TimeoutError:
            # Some releases return task-style IDs
            wait_for_task(client, exec_id, timeout=300)
    print("  assigned to site")


def provision_device(client, *, mgmt_ip: str, hierarchy: str, dry_run: bool) -> None:
    if dry_run:
        print(f"  [dry-run] provision {mgmt_ip} at {hierarchy}")
        return
    resp = as_dict(
        client.sda.provision_wired_device(
            active_validation=False,
            deviceManagementIpAddress=mgmt_ip,
            siteNameHierarchy=hierarchy,
        )
    )
    task_id = extract_task_id(resp)
    if task_id:
        print(f"  waiting for provisioning task {task_id}...")
        wait_for_task(client, task_id, timeout=600)
    print("  provisioned")


def main() -> int:
    parser = argparse.ArgumentParser(description="Assign devices to site and provision on NEW CatC")
    parser.add_argument(
        "--site-hierarchy",
        default=DEFAULT_ASSIGN_HIERARCHY,
        help="Site for device assignment (building/floor; default: Global/sanjose/BLD10)",
    )
    parser.add_argument(
        "--provision-hierarchy",
        default=DEFAULT_PROVISION_HIERARCHY,
        help="Site hierarchy for SDA provision API (default: Global/sanjose/BLD10)",
    )
    parser.add_argument(
        "--fabric-hierarchy",
        default=DEFAULT_FABRIC_HIERARCHY,
        help="Fabric site area (informational; default: Global/sanjose)",
    )
    parser.add_argument(
        "--hosts",
        nargs="+",
        default=["sand-br-1", "sand-br-2"],
        help="Device hostnames",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--skip-assign",
        action="store_true",
        help="Skip site assignment (devices already assigned)",
    )
    parser.add_argument(
        "--skip-provision",
        action="store_true",
        help="Only assign, do not provision",
    )
    args = parser.parse_args()

    print("Connecting to NEW CatC...")
    client = get_client(use_target=True)
    site = find_site_by_hierarchy(client, args.site_hierarchy)
    if not site:
        print(f"Site not found: {args.site_hierarchy}", file=sys.stderr)
        return 1
    site_id = site["id"]
    print(f"Assign site: {args.site_hierarchy} ({site_id})")
    print(f"Provision site: {args.provision_hierarchy}")
    print(f"Fabric site: {args.fabric_hierarchy}")

    results: list[dict] = []
    for hostname in args.hosts:
        print(f"\n=== {hostname} ===")
        row: dict = {"hostname": hostname}
        results.append(row)
        try:
            dev = _device(client, hostname)
            mgmt = dev.get("managementIpAddress")
            row["managementIpAddress"] = mgmt
            row["networkDeviceId"] = dev.get("id")

            if not args.skip_assign:
                print("  assign to site...")
                assign_device(client, site_id=site_id, mgmt_ip=mgmt, dry_run=args.dry_run)
                time.sleep(2)

            if not args.skip_provision:
                print("  provision wired device...")
                provision_device(
                    client,
                    mgmt_ip=mgmt,
                    hierarchy=args.provision_hierarchy,
                    dry_run=args.dry_run,
                )

            if not args.dry_run:
                updated = _device(client, hostname)
                row["siteIdAfter"] = updated.get("siteId")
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
            print("  done")
        except Exception as exc:
            row["status"] = "error"
            row["error"] = str(exc)
            print(f"  FAILED: {exc}", file=sys.stderr)

    ok = sum(1 for r in results if r.get("status") == "ok")
    print(f"\nFinished: {ok}/{len(results)} succeeded")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
