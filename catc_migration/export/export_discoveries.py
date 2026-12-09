"""
Export all Catalyst Center discovery job names and properties from OLD CatC.

Example:
  py -m catc_migration.export.export_discoveries
  py -m catc_migration.export.export_discoveries -o exports/old_catc_discoveries.json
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
from catc_migration.utils import as_dict, response_list


# Properties shown in console table (full record still in JSON)
SUMMARY_FIELDS = (
    "name",
    "id",
    "discoveryType",
    "discoveryStatus",
    "discoveryCondition",
    "ipAddressList",
    "numDevices",
    "protocolOrder",
    "timeOut",
    "retryCount",
    "isAutoCdp",
    "preferredMgmtIPMethod",
    "netconfPort",
    "globalCredentialIdList",
)


SENSITIVE_KEYS = frozenset({
    "passwordList",
    "enablePasswordList",
    "snmpAuthPassphrase",
    "snmpPrivPassphrase",
    "snmpRoCommunity",
    "snmpRwCommunity",
})


def _redact_secrets(record: dict) -> dict:
    out = dict(record)
    for key in SENSITIVE_KEYS:
        if key in out and out[key] and out[key] != "NO!$DATA!$":
            out[key] = "***REDACTED***"
        elif key in out and out[key] == "NO!$DATA!$":
            out[key] = "(stored in CatC)"
    return out


def _credential_name_map(client) -> dict[str, str]:
    """Resolve global credential UUIDs to credential names (no secrets)."""
    mapping: dict[str, str] = {}
    try:
        all_creds = as_dict(client.discovery.get_all_global_credentials())
        resp = all_creds.get("response")
        if isinstance(resp, dict):
            for group in resp.values():
                if not isinstance(group, list):
                    continue
                for cred in group:
                    cid = cred.get("id") or cred.get("instanceUuid")
                    if cid:
                        mapping[cid] = cred.get("description") or cred.get("username") or cid
        elif isinstance(resp, list):
            for cred in resp:
                cid = cred.get("id") or cred.get("instanceUuid")
                if cid:
                    mapping[cid] = cred.get("credentialName") or cred.get("description") or cid
        if mapping:
            return mapping
    except Exception:
        pass

    for st in ("CLI", "SNMPV2_READ_COMMUNITY", "SNMPV2_WRITE_COMMUNITY", "SNMPV3", "NETCONF"):
        try:
            for cred in response_list(
                client.discovery.get_global_credentials(credential_sub_type=st)
            ):
                cid = cred.get("id") or cred.get("instanceUuid")
                if cid:
                    mapping[cid] = cred.get("credentialName") or cred.get("name") or cid
        except Exception:
            continue
    return mapping


def fetch_all_discoveries(client) -> list[dict]:
    disc = client.discovery
    count_resp = as_dict(disc.get_count_of_all_discovery_jobs())
    total = count_resp.get("response")
    if not isinstance(total, int):
        total = 500
    if total <= 0:
        return []

    batch = as_dict(disc.get_discoveries_by_range(start_index=1, records_to_return=total))
    items = batch.get("response")
    if not isinstance(items, list):
        return []

    detailed: list[dict] = []
    for item in items:
        did = item.get("id")
        if not did:
            detailed.append(item)
            continue
        try:
            full = as_dict(disc.get_discovery_by_id(id=str(did)))
            record = full.get("response") if isinstance(full.get("response"), dict) else item
        except Exception as exc:
            record = {**item, "_detailError": str(exc)}
        detailed.append(_redact_secrets(record))
    return detailed


def enrich_with_credential_names(records: list[dict], cred_map: dict[str, str]) -> None:
    for rec in records:
        ids = rec.get("globalCredentialIdList") or []
        if isinstance(ids, list) and ids:
            rec["globalCredentialNames"] = [
                cred_map.get(i, i) for i in ids
            ]


def print_discoveries_console(records: list[dict], *, appliance: str) -> None:
    print("")
    print("=" * 88)
    print(f"Catalyst Center discovery jobs — {appliance}")
    print(f"Total: {len(records)}")
    print("=" * 88)

    for i, rec in enumerate(records, 1):
        print(f"\n[{i}] {rec.get('name', '?')}  (id={rec.get('id')})")
        print("-" * 72)
        for key in sorted(rec.keys()):
            if key.startswith("_"):
                continue
            val = rec[key]
            if key in ("passwordList", "enablePasswordList", "snmpAuthPassphrase", "snmpPrivPassphrase"):
                val = "***" if val else val
            if isinstance(val, (dict, list)) and key not in SUMMARY_FIELDS:
                if isinstance(val, list) and len(val) > 6:
                    print(f"  {key}: [{len(val)} items] {val[:3]}...")
                else:
                    print(f"  {key}: {json.dumps(val, default=str)}")
            else:
                print(f"  {key}: {val}")

    print("")
    print("=" * 88)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export all discovery names and properties from OLD CatC"
    )
    parser.add_argument(
        "-o",
        "--output",
        default="exports/old_catc_discoveries.json",
        help="Output JSON path",
    )
    parser.add_argument("--no-print", action="store_true")
    parser.add_argument(
        "--cluster",
        choices=("old", "new"),
        default="old",
        help="CatC cluster (default: old)",
    )
    args = parser.parse_args()

    print(f"Connecting to {args.cluster.upper()} CatC...")
    try:
        client = get_client(
            prefix=args.cluster.upper(),
            use_target=(args.cluster == "new"),
        )
        records = fetch_all_discoveries(client)
        cred_map = _credential_name_map(client)
        enrich_with_credential_names(records, cred_map)

        bundle = {
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "catalyst_center": getattr(client, "base_url", ""),
            "discovery_count": len(records),
            "global_credential_id_to_name": cred_map,
            "discoveries": records,
        }

        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(bundle, f, indent=2)

        if not args.no_print:
            print_discoveries_console(records, appliance=bundle["catalyst_center"])
        print(f"\nSaved {len(records)} discovery job(s) to {args.output}")
    except Exception as exc:
        print("Export failed:", exc, file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
