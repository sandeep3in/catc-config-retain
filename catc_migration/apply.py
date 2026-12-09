"""
Step 2. Program NEW Catalyst Center from a JSON snapshot.

This command does not log in to the old cluster. It reads only the files
written by collect.

Example:
  py -m catc_migration.apply --in snapshots/old-catc --dry-run
  py -m catc_migration.apply --in snapshots/old-catc
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.importer.import_discoveries import (
    _credential_name_to_id,
    _existing_names,
    _required_env,
    ensure_global_credentials,
    import_one,
)
from catc_migration.importer.import_fabric_site import import_fabric_site
from catc_migration.importer.import_wireless_profile import (
    _enterprise_ssid_payload,
    _maybe_wait,
    _profile_exists,
    _ssid_exists,
)
from catc_migration.migrate.migrate_ip_pools import (
    _address_space,
    _create_and_wait,
    _pages,
    _site_maps,
)
from catc_migration.migrate.migrate_site_hierarchy import _create_batch, _existing_hierarchies
from catc_migration.utils import as_dict


def _load(path: Path) -> dict:
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def apply_sites(client, bundle: dict, *, dry_run: bool) -> int:
    payloads = [(item["hierarchy"], item["payload"]) for item in bundle.get("sites") or []]
    payloads.sort(key=lambda item: (item[0].count("/"), item[0]))
    existing = _existing_hierarchies(client)
    missing = [(hierarchy, body) for hierarchy, body in payloads if hierarchy not in existing]
    print(f"Sites: snapshot has {len(payloads)}; {len(missing)} missing on NEW")
    if not missing:
        return 0
    if dry_run:
        for hierarchy, body in missing[:30]:
            print(f"  [dry-run] [{body.get('type')}] {hierarchy}")
        if len(missing) > 30:
            print(f"  ... and {len(missing) - 30} more")
        return 0

    batch: list[dict] = []
    batch_depth = None
    for hierarchy, body in missing:
        depth = hierarchy.count("/")
        if batch and (depth != batch_depth or len(batch) >= 50):
            print(f"  creating {len(batch)} site(s) at depth {batch_depth}...")
            _create_batch(client, batch)
            batch = []
            time.sleep(1)
        batch.append(body)
        batch_depth = depth
    if batch:
        print(f"  creating {len(batch)} site(s) at depth {batch_depth}...")
        _create_batch(client, batch)
    return 0


def apply_ip_pools(client, bundle: dict, *, dry_run: bool) -> int:
    _, new_by_path = _site_maps(client)
    ns = client.network_settings
    existing_globals = {
        pool.get("name"): pool
        for pool in _pages(ns.retrieves_global_ip_address_pools)
        if pool.get("name")
    }
    existing_subs = {
        (pool.get("siteId"), pool.get("name"))
        for pool in _pages(ns.retrieves_ip_address_subpools)
        if pool.get("name")
    }
    old_to_new: dict[str, str] = {}
    failures = 0
    print(f"IP pools: {len(bundle.get('global_pools') or [])} global, {len(bundle.get('site_pools') or [])} reservations")

    for pool in bundle.get("global_pools") or []:
        name = pool.get("name")
        addr = pool.get("addressSpace") or {}
        old_id = pool.get("id")
        if not name or not addr.get("subnet"):
            print(f"  skip invalid global pool {name}", file=sys.stderr)
            failures += 1
            continue
        if name in existing_globals:
            new_id = existing_globals[name].get("id")
            print(f"  (exists) global {name}")
            if old_id and new_id:
                old_to_new[old_id] = new_id
            continue
        payload = {
            "name": name,
            "poolType": pool.get("poolType") or "Generic",
            "addressSpace": {"subnet": addr["subnet"], "prefixLength": addr["prefixLength"]},
        }
        if dry_run:
            print(f"  [dry-run] global {name} {addr['subnet']}/{addr['prefixLength']}")
            if old_id:
                old_to_new[old_id] = "dry-run"
            continue
        try:
            result = ns.create_a_global_ip_address_pool(payload=payload, active_validation=False)
            _create_and_wait(client, result, name)
        except Exception as exc:
            print(f"  FAILED global {name}: {exc}", file=sys.stderr)
            failures += 1
            continue
        created = next(
            (item for item in _pages(ns.retrieves_global_ip_address_pools) if item.get("name") == name),
            None,
        )
        if not created or not created.get("id"):
            print(f"  FAILED global {name}: not visible after create", file=sys.stderr)
            failures += 1
            continue
        existing_globals[name] = created
        if old_id:
            old_to_new[old_id] = created["id"]
        print(f"  created global {name}")

    for record in bundle.get("site_pools") or []:
        name = record.get("name")
        hierarchy = record.get("siteHierarchy")
        if not name or not hierarchy:
            print(f"  skip reservation {name}: no site hierarchy", file=sys.stderr)
            failures += 1
            continue
        target_site = new_by_path.get(hierarchy)
        if not target_site:
            print(f"  skip {hierarchy} / {name}: site is not on NEW", file=sys.stderr)
            failures += 1
            continue
        if (target_site, name) in existing_subs:
            print(f"  (exists) {hierarchy} / {name}")
            continue
        old_gid = (record.get("ipV4AddressSpace") or {}).get("globalPoolId")
        new_gid = old_to_new.get(old_gid) or ("dry-run" if dry_run else None)
        if not new_gid:
            print(f"  skip {name}: global pool was not created", file=sys.stderr)
            failures += 1
            continue
        v4 = _address_space(record.get("ipV4AddressSpace"), new_gid)
        if not v4:
            print(f"  skip {name}: no IPv4 subnet", file=sys.stderr)
            failures += 1
            continue
        if dry_run:
            print(f"  [dry-run] {hierarchy} / {name} {v4['subnet']}/{v4['prefixLength']}")
            continue
        payload = {
            "name": name,
            "poolType": record.get("poolType") or "Generic",
            "siteId": target_site,
            "siteName": hierarchy.split("/")[-1],
            "ipV4AddressSpace": v4,
        }
        try:
            result = ns.reservecreate_ip_address_subpools(payload=payload, active_validation=False)
            _create_and_wait(client, result, f"{hierarchy} / {name}")
            existing_subs.add((target_site, name))
            print(f"  created {hierarchy} / {name}")
        except Exception as exc:
            err = str(exc).lower()
            if "already exists" in err or "duplicate" in err:
                print(f"  (exists) {hierarchy} / {name}")
            else:
                print(f"  FAILED {hierarchy} / {name}: {exc}", file=sys.stderr)
                failures += 1
    return failures


def apply_discoveries(client, bundle: dict, *, dry_run: bool, attach_env: bool) -> int:
    discoveries = bundle.get("discoveries") or []
    print(f"Discoveries: {len(discoveries)} job(s) in the snapshot")
    if not discoveries:
        return 0
    env_credential_ids = None
    if attach_env:
        print("Creating discovery credentials from .env when they are missing...")
        ensure_global_credentials(client, dry_run=dry_run)
        names = [
            _required_env("DISCOVERY_CLI_CRED_NAME"),
            _required_env("DISCOVERY_SNMP_RO_CRED_NAME"),
            _required_env("DISCOVERY_SNMP_RW_CRED_NAME"),
        ]
        netconf_name = _required_env("DISCOVERY_NETCONF_CRED_NAME")
        new_name_to_id = _credential_name_to_id(client)
        if netconf_name in new_name_to_id:
            names.append(netconf_name)
        elif "defaultNetConfPort" in new_name_to_id:
            print("Using the existing NETCONF credential defaultNetConfPort")
            names.append("defaultNetConfPort")
        else:
            names.append(netconf_name)
        missing = [name for name in names if name not in new_name_to_id]
        if missing and not dry_run:
            raise ValueError("Credential(s) were not created on NEW: " + ", ".join(missing))
        env_credential_ids = [new_name_to_id[name] for name in names if name in new_name_to_id]
    else:
        new_name_to_id = _credential_name_to_id(client) if not dry_run else {}
        print("Discovery passwords are not in the JSON. Jobs keep the credential names from the snapshot.")

    existing = _existing_names(client) if not dry_run else set()
    failures = 0
    old_id_to_name = bundle.get("global_credential_id_to_name") or {}
    for index, record in enumerate(discoveries, 1):
        name = record.get("name", "?")
        print(f"  [{index}/{len(discoveries)}] {name}")
        row = import_one(
            client,
            record,
            old_id_to_name=old_id_to_name,
            new_name_to_id=new_name_to_id,
            dry_run=dry_run,
            skip_existing=True,
            existing=existing,
            credential_ids=env_credential_ids,
        )
        status = row.get("status")
        if status in ("imported", "dry_run", "skipped"):
            print(f"    {status}")
        else:
            failures += 1
            print(f"    FAILED: {row.get('error', status)}", file=sys.stderr)
    return failures


def apply_wireless(client, bundle: dict, *, dry_run: bool) -> int:
    profile_name = bundle.get("profile_name") or "wireless-profile"
    prof_items = bundle.get("profile_list") or []
    ssids = bundle.get("ssids") or {}
    if not prof_items:
        print(f"  skip {profile_name}: no profile data", file=sys.stderr)
        return 1
    details = (prof_items[0].get("profileDetails") or prof_items[0]).copy()
    details.pop("instanceUuid", None)
    details.pop("version", None)
    for ssid in details.get("ssidDetails") or []:
        flex = ssid.get("flexConnect")
        if isinstance(flex, dict) and flex.get("localToVlan") not in (None, ""):
            try:
                flex["localToVlan"] = int(flex["localToVlan"])
            except (TypeError, ValueError):
                pass

    failures = 0
    print(f"Wireless profile {profile_name}: {len(ssids)} SSID(s)")
    for ssid_name, detail in ssids.items():
        if isinstance(detail, list):
            detail = detail[0] if detail else {}
        if _ssid_exists(client, ssid_name):
            print(f"  (exists) SSID {ssid_name}")
            continue
        payload = _enterprise_ssid_payload(detail)
        if dry_run:
            print(f"  [dry-run] SSID {ssid_name}")
            continue
        try:
            response = as_dict(
                client.wireless.create_enterprise_ssid(active_validation=False, payload=payload)
            )
            _maybe_wait(client, response, f"create SSID {ssid_name}")
            print(f"  created SSID {ssid_name}")
        except Exception as exc:
            failures += 1
            print(f"  FAILED SSID {ssid_name}: {exc}", file=sys.stderr)

    if _profile_exists(client, profile_name):
        print(f"  (exists) profile {profile_name}")
        return failures
    if dry_run:
        print(f"  [dry-run] profile {profile_name}")
        return failures
    try:
        response = as_dict(
            client.wireless.create_wireless_profile(active_validation=False, profileDetails=details)
        )
        _maybe_wait(client, response, f"create profile {profile_name}")
        print(f"  created profile {profile_name}")
    except Exception as exc:
        failures += 1
        print(f"  FAILED profile {profile_name}: {exc}", file=sys.stderr)
    return failures


def apply_config(
    in_dir: Path,
    *,
    dry_run: bool,
    lisp_bgp: bool,
    attach_env: bool,
    skip_sites: bool,
    skip_pools: bool,
    skip_discoveries: bool,
    skip_fabrics: bool,
    skip_wireless: bool,
) -> int:
    manifest_path = in_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"No snapshot manifest at {manifest_path}")
    manifest = _load(manifest_path)
    files = manifest.get("files") or {}
    print("Connecting to NEW CatC...")
    client = get_client(prefix="NEW", use_target=True)
    failures = 0

    if not skip_sites:
        print("--- Sites ---")
        failures += apply_sites(client, _load(in_dir / files["sites"]), dry_run=dry_run)
    if not skip_pools:
        print("--- IP pools ---")
        failures += apply_ip_pools(client, _load(in_dir / files["ip_pools"]), dry_run=dry_run)
    if not skip_discoveries:
        print("--- Discoveries ---")
        failures += apply_discoveries(
            client,
            _load(in_dir / files["discoveries"]),
            dry_run=dry_run,
            attach_env=attach_env,
        )
    if not skip_fabrics:
        print("--- Fabric sites ---")
        fabric_files = files.get("fabrics") or []
        print(f"Fabric files: {len(fabric_files)}")
        for relative in fabric_files:
            bundle = _load(in_dir / relative)
            hierarchy = bundle.get("site_hierarchy") or relative
            print(f"  {hierarchy}")
            try:
                import_fabric_site(
                    client,
                    bundle,
                    dry_run=dry_run,
                    include_devices=False,
                    lisp_bgp=lisp_bgp,
                )
            except Exception as exc:
                failures += 1
                print(f"  FAILED {hierarchy}: {exc}", file=sys.stderr)
    if not skip_wireless:
        print("--- Wireless ---")
        wireless_files = files.get("wireless") or []
        print(f"Wireless files: {len(wireless_files)}")
        for relative in wireless_files:
            failures += apply_wireless(client, _load(in_dir / relative), dry_run=dry_run)

    if dry_run:
        print("Dry run only. NEW CatC was not changed.")
    else:
        print("Apply finished.")
    if failures:
        print(f"Completed with {failures} failure(s).", file=sys.stderr)
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Step 2: program NEW Catalyst Center from a retained JSON snapshot"
    )
    parser.add_argument(
        "--in",
        dest="in_dir",
        required=True,
        help="Snapshot folder written by collect, for example snapshots/old-catc",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print the plan and do not change NEW")
    parser.add_argument(
        "--lisp-bgp",
        action="store_true",
        help="Create fabric sites with LISP/BGP instead of the control plane stored in the JSON",
    )
    parser.add_argument(
        "--attach-env-credentials",
        action="store_true",
        help="Create DISCOVERY_* credentials from .env and attach them to every discovery job",
    )
    parser.add_argument("--skip-sites", action="store_true")
    parser.add_argument("--skip-pools", action="store_true")
    parser.add_argument("--skip-discoveries", action="store_true")
    parser.add_argument("--skip-fabrics", action="store_true")
    parser.add_argument("--skip-wireless", action="store_true")
    args = parser.parse_args()
    if args.attach_env_credentials and not os.environ.get("DISCOVERY_CLI_CRED_NAME"):
        print("Set DISCOVERY_* in .env before --attach-env-credentials.", file=sys.stderr)
        return 1
    try:
        return apply_config(
            Path(args.in_dir),
            dry_run=args.dry_run,
            lisp_bgp=args.lisp_bgp,
            attach_env=args.attach_env_credentials,
            skip_sites=args.skip_sites,
            skip_pools=args.skip_pools,
            skip_discoveries=args.skip_discoveries,
            skip_fabrics=args.skip_fabrics,
            skip_wireless=args.skip_wireless,
        )
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
