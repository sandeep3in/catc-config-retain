"""
Import SD-Access fabric site configuration onto NEW Catalyst Center (target).

Example:
  py -m catc_migration.importer.import_fabric_site -i exports/sanjose_fabric.json --dry-run
  py -m catc_migration.importer.import_fabric_site -i exports/sanjose_fabric.json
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
    extract_task_id,
    find_fabric_site,
    find_site_by_hierarchy,
    pool_names_on_target,
    response_list,
    strip_record,
    wait_for_task,
)


def _load_bundle(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("Import file must be a JSON object")
    return data


def _maybe_wait(client, result, label: str) -> None:
    task_id = extract_task_id(result)
    if task_id:
        print(f"  waiting for task {task_id} ({label})...")
        wait_for_task(client, task_id)


def _import_ip_pools(client, pools: list, site_hierarchy: str, dry_run: bool) -> None:
    if not pools:
        return
    site = find_site_by_hierarchy(client, site_hierarchy)
    if not site:
        raise ValueError(f"Target site missing: {site_hierarchy}")
    target_site_id = site["id"]
    ns = client.network_settings
    names_needed = set()
    for p in pools:
        n = p.get("name") or p.get("groupName")
        if n:
            names_needed.add(n)
    existing = pool_names_on_target(client, names_needed)
    print(f"--- IP pools ({len(pools)} referenced, {len(existing)} already on target) ---")
    for p in pools:
        name = p.get("name") or p.get("groupName")
        if not name or name in existing:
            if name:
                print(f"  (skip/exists) {name}")
            continue
        addr = p.get("ipV4AddressSpace") or p.get("ipPools", [{}])[0]
        subnet = addr.get("subnet") if isinstance(addr, dict) else None
        prefix = addr.get("prefixLength") if isinstance(addr, dict) else None
        if not subnet or prefix is None:
            print(f"  (skip) {name}: no subnet info in export")
            continue
        payload = {
            "name": name,
            "siteId": target_site_id,
            "poolType": p.get("poolType") or "Generic",
            "ipV4AddressSpace": {
                "subnet": subnet,
                "prefixLength": prefix,
                "gatewayIpAddress": addr.get("gatewayIpAddress") or addr.get("gateways", [None])[0],
                "dhcpServerIps": addr.get("dhcpServerIps") or p.get("ipPools", [{}])[0].get("dhcpServerIps"),
            },
        }
        payload["ipV4AddressSpace"] = {
            k: v for k, v in payload["ipV4AddressSpace"].items() if v is not None
        }
        if dry_run:
            print(f"  [dry-run] create site pool {name}")
            continue
        try:
            resp = ns.create_a_site_ip_address_pool(active_validation=False, payload=payload)
            _maybe_wait(client, resp, f"pool {name}")
            print(f"  created pool {name}")
            existing.add(name)
            time.sleep(0.5)
        except Exception as exc:
            err = str(exc).lower()
            if "already exists" in err or "duplicate" in err:
                print(f"  (exists) {name}")
                existing.add(name)
            else:
                print(f"  FAILED pool {name}: {exc}", file=sys.stderr)


def _ensure_wired_telemetry(client, site_id: str, dry_run: bool) -> None:
    """SDA fabric site creation requires wired client data collection on the site."""
    ns = client.network_settings
    current = ns.retrieve_telemetry_settings_for_a_site(id=site_id, inherited=True)
    resp = (current.get("response") if isinstance(current, dict) else {}) or {}
    wired = resp.get("wiredDataCollection") or {}
    if wired.get("enableWiredDataCollection") is True:
        print("  wired data collection already enabled")
        return
    payload = {"wiredDataCollection": {"enableWiredDataCollection": True}}
    if dry_run:
        print(f"  [dry-run] enable wiredDataCollection on site {site_id}")
        return
    result = ns.set_telemetry_settings_for_a_site(
        id=site_id, payload=payload, active_validation=False
    )
    _maybe_wait(client, result, "wired telemetry")
    print("  enabled wired client data collection (telemetry)")


def _infra_anycast_gateway(bundle: dict) -> dict | None:
    for gw in bundle.get("anycast_gateways") or []:
        if gw.get("virtualNetworkName") == "INFRA_VN":
            return gw
    return None


def _import_infra_vn(
    client,
    sda,
    *,
    hierarchy: str,
    fabric_id: str,
    bundle: dict,
    dry_run: bool,
) -> bool:
    """
    INFRA_VN uses the business API: add_vn + add_ip_pool_in_sda_virtual_network.
    The IP pool (tform-reserve-50) creates L2 + anycast automatically.
    """
    gw = _infra_anycast_gateway(bundle)
    if not gw:
        return False

    vn_name = "INFRA_VN"
    ip_pool = gw.get("ipPoolName") or "tform-reserve-50"
    vlan_name = gw.get("vlanName") or "9_10_50_0-INFRA_VN"
    vlan_id = gw.get("vlanId") or 1024

    print("--- INFRA_VN (business API + IP pool) ---")
    if dry_run:
        print(f"  [dry-run] add_vn: {vn_name} on {hierarchy}")
        print(f"  [dry-run] add_ip_pool: {ip_pool} vlan {vlan_name}/{vlan_id}")
        return True

    existing = response_list(
        sda.get_layer3_virtual_networks(fabric_id=fabric_id, virtual_network_name=vn_name)
    )
    if not existing:
        try:
            resp = sda.add_vn(
                siteNameHierarchy=hierarchy,
                virtualNetworkName=vn_name,
                active_validation=False,
            )
            _maybe_wait(client, resp, vn_name)
            print(f"  associated L3 VN {vn_name}")
        except Exception as exc:
            err = str(exc).lower()
            if "already exists" not in err and "duplicate" not in err:
                print(f"  FAILED add_vn {vn_name}: {exc}", file=sys.stderr)
                return False
            print(f"  (exists) L3 VN {vn_name}")

    existing_ag = response_list(
        sda.get_anycast_gateways(fabric_id=fabric_id, virtual_network_name=vn_name)
    )
    if existing_ag:
        print(f"  (exists) INFRA_VN anycast with {existing_ag[0].get('ipPoolName')}")
        return True

    try:
        resp = sda.add_ip_pool_in_sda_virtual_network(
            siteNameHierarchy=hierarchy,
            virtualNetworkName=vn_name,
            ipPoolName=ip_pool,
            vlanId=str(vlan_id),
            vlanName=vlan_name,
            trafficType=gw.get("trafficType") or "DATA",
            poolType="AP",
            active_validation=False,
        )
        _maybe_wait(client, resp, f"INFRA_VN pool {ip_pool}")
        print(f"  INFRA_VN pool {ip_pool} (L2 + anycast created)")
    except Exception as exc:
        print(f"  FAILED INFRA_VN pool {ip_pool}: {exc}", file=sys.stderr)
        return False
    return True


def import_fabric_site(
    client,
    bundle: dict,
    *,
    dry_run: bool = False,
    include_devices: bool = False,
    skip_pools: bool = False,
    skip_anycast: bool = False,
    lisp_bgp: bool = False,
) -> None:
    hierarchy = bundle["site_hierarchy"]
    source_fabric_id = bundle["source_fabric_id"]
    sda = client.sda

    site = find_site_by_hierarchy(client, hierarchy)
    if not site:
        raise ValueError(
            f"Target site {hierarchy} not found. Create site hierarchy on NEW CatC first."
        )

    print("--- Prerequisites ---")
    _ensure_wired_telemetry(client, site["id"], dry_run)

    existing_fs = find_fabric_site(client, site_id=site["id"], hierarchy=hierarchy)
    fabric_id = existing_fs["id"] if existing_fs else None

    print(f"--- Fabric site {hierarchy} ---")
    fs = bundle["fabric_site"]
    if existing_fs:
        print(f"  fabric site already exists (id={fabric_id})")
    else:
        # 3.1 requires siteId. isPubSubEnabled false selects LISP/BGP.
        payload = [
            strip_record(
                {
                    "siteId": site["id"],
                    "authenticationProfileName": fs.get("authenticationProfileName"),
                    "isPubSubEnabled": False if lisp_bgp else fs.get("isPubSubEnabled", False),
                }
            )
        ]
        protocol = "LISP/BGP" if payload[0].get("isPubSubEnabled") is False else "LISP Pub/Sub"
        print(f"  control plane: {protocol}")
        if dry_run:
            print(f"  [dry-run] add_fabric_site: {payload}")
            fabric_id = fabric_id or bundle.get("source_fabric_id") or "dry-run-fabric-id"
        else:
            try:
                resp = sda.add_fabric_site(payload=payload, active_validation=False)
            except Exception:
                resp = sda.add_site(
                    siteNameHierarchy=hierarchy,
                    fabricType="FABRIC_SITE",
                    active_validation=False,
                )
            _maybe_wait(client, resp, "fabric site")
            time.sleep(2)
            existing_fs = find_fabric_site(client, site_id=site["id"], hierarchy=hierarchy)
            if not existing_fs:
                raise RuntimeError("Fabric site creation did not appear on target")
            fabric_id = existing_fs["id"]
            print(f"  created fabric site id={fabric_id}")

    if not fabric_id:
        raise RuntimeError("Could not resolve target fabric site id")

    if not skip_pools:
        _import_ip_pools(client, bundle.get("referenced_ip_pools") or [], hierarchy, dry_run)

    print("--- Transit networks ---")
    existing_transit_names = {
        t.get("name")
        for t in response_list(sda.get_transit_networks())
        if t.get("name")
    }
    for tn in bundle.get("transit_networks") or []:
        body = strip_record(tn, {"id", "siteId"})
        if body.get("name") in existing_transit_names:
            print(f"  (exists) {body.get('name')}")
            continue
        if dry_run:
            print(f"  [dry-run] add_transit_networks: {body.get('name')}")
            continue
        try:
            resp = sda.add_transit_networks(payload=[body], active_validation=False)
            _maybe_wait(client, resp, f"transit {body.get('name')}")
            print(f"  transit {body.get('name')}")
        except Exception as exc:
            err = str(exc).lower()
            if "already exists" in err or "duplicate" in err:
                print(f"  (exists) {body.get('name')}")
            else:
                print(f"  FAILED transit {body.get('name')}: {exc}", file=sys.stderr)

    print("--- Authentication profiles ---")
    for ap in bundle.get("authentication_profiles") or []:
        body = strip_record(ap, {"id", "fabricId"})
        body["fabricId"] = fabric_id
        if dry_run:
            print(f"  [dry-run] update_authentication_profile: {body.get('authenticationProfileName')}")
            continue
        try:
            resp = sda.update_authentication_profile(payload=[body], active_validation=False)
            _maybe_wait(client, resp, body.get("authenticationProfileName", "auth"))
            print(f"  auth profile {body.get('authenticationProfileName')}")
        except Exception as exc:
            print(f"  FAILED auth {body.get('authenticationProfileName')}: {exc}", file=sys.stderr)

    print("--- Layer 3 virtual networks ---")
    _import_infra_vn(client, sda, hierarchy=hierarchy, fabric_id=fabric_id, bundle=bundle, dry_run=dry_run)
    for vn in bundle.get("layer3_virtual_networks") or []:
        if vn.get("virtualNetworkName") == "INFRA_VN":
            continue
        fabric_ids = vn.get("fabricIds") or []
        if source_fabric_id not in fabric_ids:
            continue
        body = {
            "virtualNetworkName": vn["virtualNetworkName"],
            "fabricIds": [fabric_id],
        }
        if dry_run:
            print(f"  [dry-run] add_layer3: {body['virtualNetworkName']}")
            continue
        try:
            resp = sda.add_layer3_virtual_networks(payload=[body], active_validation=False)
            _maybe_wait(client, resp, body["virtualNetworkName"])
            print(f"  L3 VN {body['virtualNetworkName']}")
        except Exception as exc:
            err = str(exc).lower()
            if "already exists" in err or "duplicate" in err:
                print(f"  (exists) L3 VN {body['virtualNetworkName']}")
            else:
                print(f"  FAILED L3 VN {body['virtualNetworkName']}: {exc}", file=sys.stderr)

    print("--- Layer 2 virtual networks ---")
    for vn in bundle.get("layer2_virtual_networks") or []:
        if vn.get("associatedLayer3VirtualNetworkName") == "INFRA_VN":
            continue
        body = strip_record(vn, {"id", "fabricId"})
        body["fabricId"] = fabric_id
        if dry_run:
            print(f"  [dry-run] add_layer2: {body.get('vlanName')}")
            continue
        try:
            resp = sda.add_layer2_virtual_networks(payload=[body], active_validation=False)
            _maybe_wait(client, resp, body.get("vlanName", "L2"))
            print(f"  L2 VN {body.get('vlanName')}")
        except Exception as exc:
            err = str(exc).lower()
            if "already exists" in err or "duplicate" in err:
                print(f"  (exists) L2 VN {body.get('vlanName')}")
            else:
                print(f"  FAILED L2 VN {body.get('vlanName')}: {exc}", file=sys.stderr)

    if skip_anycast:
        print("--- Anycast gateways (skipped) ---")
    else:
        print("--- Anycast gateways ---")
        pool_names = {g.get("ipPoolName") for g in bundle.get("anycast_gateways") or [] if g.get("ipPoolName")}
        missing = pool_names - pool_names_on_target(client, pool_names)
        if missing and not dry_run:
            print(
                f"  WARNING: missing IP pools on target: {sorted(missing)}",
                file=sys.stderr,
            )
        for gw in bundle.get("anycast_gateways") or []:
            if gw.get("virtualNetworkName") == "INFRA_VN":
                continue
            body = strip_record(gw, {"id", "fabricId"})
            body["fabricId"] = fabric_id
            if dry_run:
                print(f"  [dry-run] add_anycast: {body.get('vlanName')}")
                continue
            try:
                resp = sda.add_anycast_gateways(payload=[body], active_validation=False)
                _maybe_wait(client, resp, body.get("vlanName", "anycast"))
                print(f"  anycast {body.get('vlanName')}")
            except Exception as exc:
                print(f"  FAILED anycast {body.get('vlanName')}: {exc}", file=sys.stderr)

    print("--- Multicast ---")
    for mc in bundle.get("multicast") or []:
        if mc.get("fabricId") != source_fabric_id:
            continue
        body = {"fabricId": fabric_id, "replicationMode": mc.get("replicationMode")}
        if dry_run:
            print(f"  [dry-run] update_multicast: {body}")
            continue
        try:
            resp = sda.update_multicast(payload=[body], active_validation=False)
            _maybe_wait(client, resp, "multicast")
            print(f"  multicast {body.get('replicationMode')}")
        except Exception as exc:
            print(f"  FAILED multicast: {exc}", file=sys.stderr)

    if include_devices:
        print("--- Fabric devices (experimental) ---")
        print(
            "  Device import requires matching networkDeviceId on target; "
            "map devices manually if needed.",
            file=sys.stderr,
        )
        for dev in bundle.get("fabric_devices") or []:
            body = strip_record(dev, {"id", "fabricId", "networkDeviceId"})
            body["fabricId"] = fabric_id
            body["siteNameHierarchy"] = hierarchy
            print(f"  (manual) roles={dev.get('deviceRoles')} — export device info only")
    else:
        n_dev = len(bundle.get("fabric_devices") or [])
        if n_dev:
            print(f"--- Skipped {n_dev} fabric device(s) (use --include-devices to review) ---")


def main() -> int:
    parser = argparse.ArgumentParser(description="Import fabric site config to NEW CatC")
    parser.add_argument("-i", "--input", required=True, help="Export JSON from export_fabric_site.py")
    parser.add_argument("--dry-run", action="store_true", help="Print planned API calls only")
    parser.add_argument(
        "--include-devices",
        action="store_true",
        help="Show device export info (UUIDs are not auto-mapped)",
    )
    parser.add_argument("--skip-pools", action="store_true", help="Do not create missing IP pools")
    parser.add_argument("--skip-anycast", action="store_true", help="Skip anycast gateway import")
    parser.add_argument(
        "--lisp-bgp",
        action="store_true",
        help="Create the fabric site with LISP/BGP (isPubSubEnabled false)",
    )
    args = parser.parse_args()

    try:
        bundle = _load_bundle(args.input)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print("Input error:", exc, file=sys.stderr)
        return 1

    print("Connecting to NEW CatC...")
    try:
        client = get_client(prefix="NEW", use_target=True)
        import_fabric_site(
            client,
            bundle,
            dry_run=args.dry_run,
            include_devices=args.include_devices,
            skip_pools=args.skip_pools,
            skip_anycast=args.skip_anycast,
            lisp_bgp=args.lisp_bgp,
        )
    except Exception as exc:
        print("Import failed:", exc, file=sys.stderr)
        return 1

    print("Import finished.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
