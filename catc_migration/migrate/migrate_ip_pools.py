"""
Copy IPAM global pools and site IP reservations from OLD Catalyst Center to NEW.

Site reservations are attached by site hierarchy, not by the source site UUID.
This does not assign pools to fabric virtual networks.

Example:
  py -m catc_migration.migrate.migrate_ip_pools --dry-run
  py -m catc_migration.migrate.migrate_ip_pools
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.utils import as_dict, extract_task_id, response_list, wait_for_task

V4_KEYS = ("subnet", "prefixLength", "gatewayIpAddress", "dhcpServers", "dnsServers")


def _pages(fn, **kwargs) -> list:
    out: list = []
    offset = 1
    limit = 500
    while True:
        try:
            batch = response_list(fn(limit=limit, offset=offset, **kwargs))
        except Exception as exc:
            if offset == 1 and not out and "500" in str(exc):
                print(f"  list returned 500; treating as empty ({exc})")
                return []
            raise
        if not batch:
            break
        out.extend(batch)
        if len(batch) < limit:
            break
        offset += limit
    return out


def _site_maps(client) -> tuple[dict[str, str], dict[str, str]]:
    """Return (id -> hierarchy, hierarchy -> id)."""
    by_id: dict[str, str] = {}
    by_path: dict[str, str] = {}
    for site in response_list(client.sites.get_site()):
        sid = site.get("id")
        path = site.get("siteNameHierarchy")
        if sid and path:
            by_id[sid] = path
            by_path[path] = sid
    return by_id, by_path


def _address_space(src: dict | None, global_id: str) -> dict | None:
    if not isinstance(src, dict) or not src.get("subnet") or src.get("prefixLength") is None:
        return None
    body = {key: src[key] for key in V4_KEYS if key in src and src[key] not in (None, [], "")}
    body["subnet"] = src["subnet"]
    body["prefixLength"] = src["prefixLength"]
    if src.get("gatewayIpAddress"):
        body["gatewayIpAddress"] = src["gatewayIpAddress"]
    body["globalPoolId"] = global_id
    return body


def _create_and_wait(client, result, label: str) -> None:
    task_id = extract_task_id(result)
    if task_id:
        wait_for_task(client, task_id, timeout=300)
        print(f"  task {task_id} completed ({label})")
        return
    print(f"  {label}: {json.dumps(as_dict(result), default=str)[:300]}")


def copy_pools(*, dry_run: bool, output: Path) -> int:
    print("Reading IP pools from OLD CatC...")
    old = get_client(prefix="OLD")
    old_by_id, _ = _site_maps(old)
    globals_ = _pages(old.network_settings.retrieves_global_ip_address_pools)
    subpools = _pages(old.network_settings.retrieves_ip_address_subpools)
    print(f"OLD has {len(globals_)} global pool(s) and {len(subpools)} site reservation(s)")

    records = []
    for pool in subpools:
        hierarchy = old_by_id.get(pool.get("siteId"))
        records.append(
            {
                "name": pool.get("name"),
                "poolType": pool.get("poolType") or "Generic",
                "siteHierarchy": hierarchy,
                "siteName": pool.get("siteName"),
                "ipV4AddressSpace": pool.get("ipV4AddressSpace"),
                "ipV6AddressSpace": pool.get("ipV6AddressSpace"),
            }
        )

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {
                "format_version": 1,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "global_pools": globals_,
                "site_pools": records,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print(f"Saved export to {output}")

    print("Reading IP pools from NEW CatC...", flush=True)
    new = get_client(prefix="NEW")
    _, new_by_path = _site_maps(new)
    print(f"NEW site map has {len(new_by_path)} path(s)", flush=True)
    ns = new.network_settings
    existing_globals = {p.get("name"): p for p in _pages(ns.retrieves_global_ip_address_pools) if p.get("name")}
    print(f"NEW global pools: {len(existing_globals)}", flush=True)
    existing_subs = {
        (p.get("siteId"), p.get("name"))
        for p in _pages(ns.retrieves_ip_address_subpools)
        if p.get("name")
    }
    print(f"NEW site reservations: {len(existing_subs)}", flush=True)

    old_to_new_global: dict[str, str] = {}
    failures = 0
    print("--- Global pools ---")
    for pool in globals_:
        name = pool.get("name")
        addr = pool.get("addressSpace") or {}
        old_id = pool.get("id")
        if not name or not addr.get("subnet"):
            print(f"  skip invalid global {name}", file=sys.stderr)
            failures += 1
            continue
        if name in existing_globals:
            new_id = existing_globals[name].get("id")
            print(f"  (exists) {name}")
            if old_id and new_id:
                old_to_new_global[old_id] = new_id
            continue
        payload = {
            "name": name,
            "poolType": pool.get("poolType") or "Generic",
            "addressSpace": {
                "subnet": addr["subnet"],
                "prefixLength": addr["prefixLength"],
            },
        }
        if dry_run:
            print(f"  [dry-run] {name} {payload['addressSpace']['subnet']}/{payload['addressSpace']['prefixLength']}")
            if old_id:
                old_to_new_global[old_id] = "dry-run"
            continue
        try:
            result = ns.create_a_global_ip_address_pool(payload=payload, active_validation=False)
            _create_and_wait(new, result, name)
        except Exception as exc:
            print(f"  FAILED global {name}: {exc}", file=sys.stderr)
            failures += 1
            continue
        time.sleep(1)
        created = next(
            (p for p in _pages(ns.retrieves_global_ip_address_pools) if p.get("name") == name),
            None,
        )
        if not created or not created.get("id"):
            print(f"  FAILED global {name}: not visible after create", file=sys.stderr)
            failures += 1
            continue
        existing_globals[name] = created
        if old_id:
            old_to_new_global[old_id] = created["id"]
        print(f"  created {name} {addr['subnet']}/{addr['prefixLength']}")

    print("--- Site reservations ---")
    created_count = 0
    for record in records:
        name = record["name"]
        hierarchy = record["siteHierarchy"]
        if not name or not hierarchy:
            print(f"  skip {name}: no site hierarchy", file=sys.stderr)
            failures += 1
            continue
        target_site = new_by_path.get(hierarchy)
        if not target_site:
            print(f"  skip {name}: {hierarchy} is not on NEW", file=sys.stderr)
            failures += 1
            continue
        if (target_site, name) in existing_subs:
            print(f"  (exists) {hierarchy} / {name}")
            continue
        old_gid = (record.get("ipV4AddressSpace") or {}).get("globalPoolId")
        new_gid = old_to_new_global.get(old_gid)
        if dry_run:
            new_gid = new_gid or "dry-run"
        if not new_gid:
            print(f"  skip {name}: global pool was not created", file=sys.stderr)
            failures += 1
            continue
        v4 = _address_space(record.get("ipV4AddressSpace"), new_gid)
        if not v4:
            print(f"  skip {name}: no IPv4 subnet", file=sys.stderr)
            failures += 1
            continue
        payload = {
            "name": name,
            "poolType": record.get("poolType") or "Generic",
            "siteId": target_site,
            "siteName": hierarchy.split("/")[-1],
            "ipV4AddressSpace": v4,
        }
        if dry_run:
            print(f"  [dry-run] {hierarchy} / {name} {v4['subnet']}/{v4['prefixLength']}")
            created_count += 1
            continue
        try:
            result = ns.reservecreate_ip_address_subpools(payload=payload, active_validation=False)
            _create_and_wait(new, result, f"{hierarchy} / {name}")
            existing_subs.add((target_site, name))
            created_count += 1
            print(f"  created {hierarchy} / {name} {v4['subnet']}/{v4['prefixLength']}")
        except Exception as exc:
            err = str(exc).lower()
            if "already exists" in err or "duplicate" in err:
                print(f"  (exists) {hierarchy} / {name}")
                existing_subs.add((target_site, name))
            else:
                print(f"  FAILED {hierarchy} / {name}: {exc}", file=sys.stderr)
                failures += 1

    if not dry_run:
        final_globals = _pages(ns.retrieves_global_ip_address_pools)
        final_subs = _pages(ns.retrieves_ip_address_subpools)
        print(
            f"NEW now has {len(final_globals)} global pool(s) and {len(final_subs)} site reservation(s). "
            f"Created {created_count} reservation(s) this run. Failures: {failures}."
        )
    else:
        print(f"Dry run only. Would create {created_count} reservation(s). Failures: {failures}.")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Copy IP pools OLD CatC -> NEW CatC")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("-o", "--output", default="exports/ip_pools.json")
    args = parser.parse_args()
    try:
        return copy_pools(dry_run=args.dry_run, output=Path(args.output))
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
