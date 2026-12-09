"""
Import wireless network profile and enterprise SSIDs from OLD CatC export to NEW.

Example:
  py -m catc_migration.importer.import_wireless_profile --profile sanjose-1 --export-only
  py -m catc_migration.importer.import_wireless_profile --profile sanjose-1
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.utils import as_dict, extract_task_id, response_list, wait_for_task

DEFAULT_PROFILE = "sanjose-1"
PROFILE_EXPORT = "exports/{profile}_wireless_profile_old.json"
SSID_EXPORT = "exports/{profile}_enterprise_ssids_old.json"

SECURITY_MAP = {
    "wpa2_enterprise": "WPA2_ENTERPRISE",
    "wpa2_personal": "WPA2_PERSONAL",
    "open": "OPEN",
    "wpa3_enterprise": "WPA3_ENTERPRISE",
    "wpa3_personal": "WPA3_PERSONAL",
}


def _wait_execution(client, execution_id: str, *, timeout: int = 600) -> dict:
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
            raise RuntimeError(
                f"Execution {execution_id} failed: {json.dumps(last, default=str)[:800]}"
            )
        time.sleep(3)
    raise TimeoutError(f"Execution {execution_id} timed out")


def _maybe_wait(client, result: dict, label: str) -> None:
    exec_id = result.get("executionId")
    if exec_id:
        print(f"  waiting for execution {exec_id} ({label})...")
        _wait_execution(client, exec_id)
        return
    task_id = extract_task_id(result)
    if task_id:
        print(f"  waiting for task {task_id} ({label})...")
        wait_for_task(client, task_id, timeout=600)


def _enterprise_ssid_payload(detail: dict) -> dict:
    d = (detail.get("ssidDetails") or [detail])[0]
    sl = (d.get("securityLevel") or "open").lower()
    sec = SECURITY_MAP.get(sl, "OPEN")
    ft = d.get("fastTransition") or "Disable"
    payload: dict = {
        "name": d["name"],
        "securityLevel": sec,
        "trafficType": d.get("trafficType") or "voicedata",
        "enableFastLane": bool(d.get("enableFastLane", False)),
        "enableMACFiltering": bool(d.get("enableMACFiltering", False)),
        "enableBroadcastSSID": bool(d.get("enableBroadcastSSID", True)),
        "fastTransition": ft,
        "enableSessionTimeOut": bool(d.get("enableSessionTimeOut", False)),
        "sessionTimeOut": int(d.get("sessionTimeOut") or 0),
        "enableClientExclusion": bool(d.get("enableClientExclusion", False)),
        "clientExclusionTimeout": int(d.get("clientExclusionTimeout") or 0),
        "enableBasicServiceSetMaxIdle": bool(d.get("enableBasicServiceSetMaxIdle", True)),
        "basicServiceSetClientIdleTimeout": int(d.get("basicServiceSetClientIdleTimeout") or 300),
        "enableDirectedMulticastService": bool(d.get("enableDirectedMulticastService", True)),
        "enableNeighborList": bool(d.get("enableNeighborList", True)),
        "mfpClientProtection": d.get("mfpClientProtection") or "Optional",
        "nasOptions": d.get("nasOptions") or [],
        "aaaOverride": bool(d.get("aaaOverride", False)),
        "coverageHoleDetectionEnable": bool(d.get("coverageHoleDetectionEnable", False)),
        "protectedManagementFrame": d.get("protectedManagementFrame") or "Optional",
        "multiPSKSettings": d.get("multiPSKSettings") or [],
        "clientRateLimit": d.get("clientRateLimit") or 0,
        "profileName": f"{d['name']}_profile",
        "policyProfileName": f"{d['name']}_profile",
    }
    if sec == "WPA2_ENTERPRISE":
        use_ft = ft in ("Enable", "Adaptive")
        payload["authKeyMgmt"] = ["dot1x", "dot1x_ft"] if use_ft else ["dot1x"]
        if use_ft and ft == "Adaptive":
            payload["fastTransition"] = "Enable"
    elif sec == "WPA2_PERSONAL":
        use_ft = ft in ("Enable", "Adaptive")
        payload["authKeyMgmt"] = ["psk", "psk_ft"] if use_ft else ["psk"]
        if use_ft and ft == "Adaptive":
            payload["fastTransition"] = "Enable"
        pp = d.get("passphrase") or ""
        if pp in ("", "NO!$DATA!$"):
            pp = os.environ.get("WIRELESS_PSK_PASSPHRASE", "")
            if not pp:
                raise ValueError(
                    f"SSID {d['name']} is WPA2-Personal and the export has no passphrase. "
                    "Set WIRELESS_PSK_PASSPHRASE in .env."
                )
            print(f"  note: PSK SSID {d['name']} uses WIRELESS_PSK_PASSPHRASE from the environment")
        payload["passphrase"] = pp
    return payload


def _ssid_exists(client, name: str) -> bool:
    try:
        items = response_list(client.wireless.get_enterprise_ssid(ssid_name=name))
        return bool(items)
    except Exception:
        return False


def _profile_exists(client, name: str) -> bool:
    items = response_list(client.wireless.get_wireless_profiles(wireless_profile_name=name))
    return bool(items)


def export_profile(old_client, profile_name: str) -> None:
    prof = response_list(old_client.wireless.get_wireless_profile(profile_name=profile_name))
    if not prof:
        raise ValueError(f"Profile {profile_name!r} not found on OLD CatC")

    profile_path = PROFILE_EXPORT.format(profile=profile_name)
    with open(profile_path, "w", encoding="utf-8") as f:
        json.dump({"profile_list": prof}, f, indent=2, default=str)
    print(f"Wrote {profile_path}")

    ssid_names = []
    for item in prof:
        pd = item.get("profileDetails") or item
        for s in pd.get("ssidDetails") or []:
            if s.get("name"):
                ssid_names.append(s["name"])

    ssids: dict = {}
    for name in ssid_names:
        items = response_list(old_client.wireless.get_enterprise_ssid(ssid_name=name))
        if items:
            ssids[name] = items[0] if len(items) == 1 else items
        else:
            print(f"  warning: enterprise SSID {name!r} not found on OLD", file=sys.stderr)

    ssid_path = SSID_EXPORT.format(profile=profile_name)
    with open(ssid_path, "w", encoding="utf-8") as f:
        json.dump(ssids, f, indent=2, default=str)
    print(f"Wrote {ssid_path} ({len(ssids)} SSIDs)")


def import_profile(
    new_client,
    profile_name: str,
    *,
    dry_run: bool = False,
    skip_ssids: bool = False,
    skip_profile: bool = False,
) -> dict:
    profile_path = PROFILE_EXPORT.format(profile=profile_name)
    ssid_path = SSID_EXPORT.format(profile=profile_name)

    with open(profile_path, encoding="utf-8") as f:
        prof_bundle = json.load(f)
    with open(ssid_path, encoding="utf-8") as f:
        ssid_bundle = json.load(f)

    prof_items = prof_bundle.get("profile_list") or []
    if not prof_items:
        raise ValueError(f"No profile data in {profile_path}")
    pd = (prof_items[0].get("profileDetails") or prof_items[0]).copy()
    pd.pop("instanceUuid", None)
    pd.pop("version", None)
    for ssid in pd.get("ssidDetails") or []:
        flex = ssid.get("flexConnect")
        if isinstance(flex, dict) and flex.get("localToVlan") not in (None, ""):
            try:
                flex["localToVlan"] = int(flex["localToVlan"])
            except (TypeError, ValueError):
                pass

    report: dict = {"profile": profile_name, "ssids": [], "profile_create": None}

    if not skip_ssids:
        for ssid_name, detail in ssid_bundle.items():
            row = {"name": ssid_name, "status": "pending"}
            report["ssids"].append(row)
            print(f"\n=== SSID {ssid_name} ===")
            try:
                if _ssid_exists(new_client, ssid_name):
                    print("  already exists on NEW")
                    row["status"] = "exists"
                    continue
                payload = _enterprise_ssid_payload(detail)
                if dry_run:
                    print(f"  [dry-run] create_enterprise_ssid: {json.dumps(payload)[:400]}...")
                    row["status"] = "dry-run"
                    continue
                resp = as_dict(
                    new_client.wireless.create_enterprise_ssid(
                        active_validation=False, payload=payload
                    )
                )
                _maybe_wait(new_client, resp, f"create SSID {ssid_name}")
                row["status"] = "created"
                print("  created")
            except Exception as exc:
                row["status"] = "error"
                row["error"] = str(exc)
                print(f"  FAILED: {exc}", file=sys.stderr)

    if not skip_profile:
        print(f"\n=== Wireless profile {profile_name} ===")
        if _profile_exists(new_client, profile_name):
            print("  profile already exists on NEW")
            report["profile_create"] = "exists"
        elif dry_run:
            print(f"  [dry-run] create_wireless_profile: {json.dumps(pd)[:500]}...")
            report["profile_create"] = "dry-run"
        else:
            resp = as_dict(
                new_client.wireless.create_wireless_profile(
                    active_validation=False,
                    profileDetails=pd,
                )
            )
            try:
                _maybe_wait(new_client, resp, f"create profile {profile_name}")
                report["profile_create"] = "created"
                print("  profile created")
            except Exception as exc:
                report["profile_create"] = "error"
                report["profile_error"] = str(exc)
                print(f"  profile FAILED: {exc}", file=sys.stderr)

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Export/import wireless profile OLD → NEW")
    parser.add_argument("--profile", default=DEFAULT_PROFILE, help="Wireless profile name")
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Export from OLD only",
    )
    parser.add_argument(
        "--import-only",
        action="store_true",
        help="Import to NEW from existing export files",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-ssids", action="store_true")
    parser.add_argument("--skip-profile", action="store_true")
    parser.add_argument("-o", "--report", default="exports/wireless_profile_import.json")
    args = parser.parse_args()

    if not args.import_only:
        print("Exporting from OLD CatC...")
        export_profile(get_client(use_target=False), args.profile)

    if args.export_only:
        return 0

    print("\nImporting to NEW CatC...")
    report = import_profile(
        get_client(use_target=True),
        args.profile,
        dry_run=args.dry_run,
        skip_ssids=args.skip_ssids,
        skip_profile=args.skip_profile,
    )

    with open(args.report, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    errors = [s for s in report.get("ssids", []) if s.get("status") == "error"]
    prof_err = report.get("profile_create") == "error"
    if prof_err or errors:
        print(f"\nCompleted with errors. Report: {args.report}")
        return 1
    print(f"\nDone. Report: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
