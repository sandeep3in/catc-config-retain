"""
Import discovery jobs from an export JSON onto NEW Catalyst Center.

Creates each discovery definition on the target cluster and leaves jobs Inactive
(does not leave discovery running). CatC only exposes POST to create jobs; each
job is stopped immediately via PUT discoveryStatus=Inactive.

Example:
  py -m catc_migration.importer.import_discoveries
  py -m catc_migration.importer.import_discoveries --dry-run
  py -m catc_migration.importer.import_discoveries -i exports/old_catc_discoveries.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.utils import as_dict, extract_task_id, response_list, wait_for_task

# Fields copied from export -> API (create / update)
IMPORT_FIELDS = (
    "name",
    "discoveryType",
    "ipAddressList",
    "protocolOrder",
    "timeOut",
    "retryCount",
    "isAutoCdp",
    "preferredMgmtIPMethod",
    "netconfPort",
    "onlyNewDevice",
    "updateMgmtIp",
    "cdpLevel",
    "lldpLevel",
    "ipFilterList",
    "userNameList",
    "enablePasswordList",
    "passwordList",
    "snmpRoCommunity",
    "snmpRwCommunity",
    "snmpRoCommunityDesc",
    "snmpRwCommunityDesc",
    "snmpUserName",
    "snmpMode",
    "snmpAuthProtocol",
    "snmpPrivProtocol",
    "snmpAuthPassphrase",
    "snmpPrivPassphrase",
    "parentDiscoveryId",
)

SKIP_VALUE_MARKERS = (
    "***REDACTED***",
    "(stored in CatC)",
    "NO!$DATA!$",
)

# On NEW CatC the NETCONF global cred may be named defaultNetConfPort
CREDENTIAL_NAME_ALIASES = {
    "netconf": ("netconf", "defaultNetConfPort"),
}

READ_ONLY_EXPORT_KEYS = frozenset({
    "id",
    "deviceIds",
    "numDevices",
    "discoveryCondition",
    "discoveryStatus",
    "globalCredentialNames",
    "globalCredentialIdList",
    "siteId",
    "_detailError",
    "cliDescriptionList",
    "snmpV3Desc",
})


def _is_usable_value(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, str):
        s = val.strip()
        if not s or s in SKIP_VALUE_MARKERS:
            return False
    if isinstance(val, list) and not val:
        return False
    return True


# Telnet first, SSH fallback (CatC: 'telnet' only or 'ssh,telnet' order string)
DEFAULT_PROTOCOL_ORDER = "Telnet,SSH"


def _normalize_protocol_order(value: str) -> str:
    """CatC accepts ssh,telnet style; preserve casing loosely."""
    parts = [p.strip() for p in value.replace(";", ",").split(",") if p.strip()]
    if not parts:
        return value
    return ",".join(parts)


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Set {name} before using --ensure-credentials")
    return value


def ensure_global_credentials(client, *, dry_run: bool = False) -> dict[str, str]:
    """
    Create CLI, SNMP, and NETCONF global credentials on NEW if missing.

    Names and secret values come only from DISCOVERY_* environment variables.
    The CLI password falls back to NEW_CATC_PASS when DISCOVERY_CLI_PASSWORD is unset.
    """
    cli_password = os.environ.get("DISCOVERY_CLI_PASSWORD") or os.environ.get("NEW_CATC_PASS")
    if not cli_password:
        raise ValueError("Set DISCOVERY_CLI_PASSWORD or NEW_CATC_PASS before using --ensure-credentials")

    wanted = {
        _required_env("DISCOVERY_CLI_CRED_NAME"): {
            "kind": "cli",
            "username": _required_env("DISCOVERY_CLI_USER"),
            "password": cli_password,
        },
        _required_env("DISCOVERY_SNMP_RO_CRED_NAME"): {
            "kind": "snmp_ro",
            "readCommunity": _required_env("DISCOVERY_SNMP_RO_COMMUNITY"),
        },
        _required_env("DISCOVERY_SNMP_RW_CRED_NAME"): {
            "kind": "snmp_rw",
            "writeCommunity": _required_env("DISCOVERY_SNMP_RW_COMMUNITY"),
        },
        _required_env("DISCOVERY_NETCONF_CRED_NAME"): {
            "kind": "netconf",
            "netconfPort": os.environ.get("DISCOVERY_NETCONF_PORT", "830"),
        },
    }

    existing = _credential_name_to_id(client)
    created: list[str] = []

    for name, spec in wanted.items():
        if name in existing:
            continue
        if dry_run:
            created.append(name)
            continue
        kind = spec["kind"]
        disc = client.discovery
        if kind == "cli":
            if not spec.get("password"):
                raise ValueError(
                    "Set DISCOVERY_CLI_PASSWORD or NEW_CATC_PASS to create the CLI credential"
                )
            disc.create_cli_credentials(
                active_validation=False,
                payload=[
                    {
                        "username": spec["username"],
                        "password": spec["password"],
                        "description": name,
                    }
                ],
            )
        elif kind == "snmp_ro":
            disc.create_snmp_read_community(
                active_validation=False,
                payload=[
                    {
                        "readCommunity": spec["readCommunity"],
                        "description": name,
                    }
                ],
            )
        elif kind == "snmp_rw":
            disc.create_snmp_write_community(
                active_validation=False,
                payload=[
                    {
                        "writeCommunity": spec["writeCommunity"],
                        "description": name,
                    }
                ],
            )
        elif kind == "netconf":
            if name not in existing:
                disc.create_netconf_credentials(
                    active_validation=False,
                    payload=[
                        {
                            "netconfPort": spec["netconfPort"],
                            "description": name,
                        }
                    ],
                )
        created.append(name)

    if created and not dry_run:
        time.sleep(1)
    return _credential_name_to_id(client)


def _credential_name_to_id(client) -> dict[str, str]:
    """Map global credential description/name -> id on target CatC."""
    mapping: dict[str, str] = {}
    try:
        all_creds = as_dict(client.discovery.get_all_global_credentials())
        resp = all_creds.get("response")
        groups: list = []
        if isinstance(resp, dict):
            groups = [g for g in resp.values() if isinstance(g, list)]
        elif isinstance(resp, list):
            groups = [resp]
        for group in groups:
            for cred in group:
                cid = cred.get("id") or cred.get("instanceUuid")
                if not cid:
                    continue
                for key in (
                    "description",
                    "credentialName",
                    "username",
                    "name",
                ):
                    label = cred.get(key)
                    if label:
                        mapping[str(label).strip()] = cid
    except Exception:
        pass

    if not mapping:
        for st in ("CLI", "SNMPV2_READ_COMMUNITY", "SNMPV2_WRITE_COMMUNITY", "SNMPV3", "NETCONF"):
            try:
                for cred in response_list(
                    client.discovery.get_global_credentials(credential_sub_type=st)
                ):
                    cid = cred.get("id") or cred.get("instanceUuid")
                    label = (
                        cred.get("credentialName")
                        or cred.get("description")
                        or cred.get("username")
                    )
                    if cid and label:
                        mapping[str(label).strip()] = cid
            except Exception:
                continue
    return mapping


def _map_credential_ids(
    record: dict,
    *,
    old_id_to_name: dict[str, str],
    new_name_to_id: dict[str, str],
) -> list[str]:
    names = record.get("globalCredentialNames")
    if isinstance(names, list) and names:
        cred_names = [str(n).strip() for n in names]
    else:
        cred_names = []
        for old_id in record.get("globalCredentialIdList") or []:
            name = old_id_to_name.get(old_id)
            if name:
                cred_names.append(name)

    mapped: list[str] = []
    missing: list[str] = []
    for name in cred_names:
        nid = new_name_to_id.get(name)
        if not nid:
            for alias in CREDENTIAL_NAME_ALIASES.get(name, (name,)):
                nid = new_name_to_id.get(alias)
                if nid:
                    break
        if nid:
            if nid not in mapped:
                mapped.append(nid)
        else:
            missing.append(name)
    if missing:
        raise ValueError(
            f"Global credential(s) not found on target CatC: {', '.join(missing)}"
        )
    return mapped


def _build_create_body(
    record: dict,
    global_credential_id_list: list[str],
    *,
    protocol_order: str | None = None,
) -> dict[str, Any]:
    rec = dict(record)
    # Inline CLI/SNMP secrets are not in export; omit partial inline creds
    if not _is_usable_value(rec.get("passwordList")):
        for k in (
            "userNameList",
            "passwordList",
            "enablePasswordList",
            "snmpAuthPassphrase",
            "snmpPrivPassphrase",
            "snmpRoCommunity",
            "snmpRwCommunity",
        ):
            rec.pop(k, None)
    if not _is_usable_value(rec.get("snmpAuthPassphrase")):
        for k in (
            "snmpUserName",
            "snmpMode",
            "snmpAuthProtocol",
            "snmpPrivProtocol",
            "snmpV3Desc",
        ):
            rec.pop(k, None)
    body: dict[str, Any] = {"globalCredentialIdList": global_credential_id_list}
    for key in IMPORT_FIELDS:
        if key not in rec or key in READ_ONLY_EXPORT_KEYS:
            continue
        val = rec[key]
        if not _is_usable_value(val):
            continue
        if key == "protocolOrder" and isinstance(val, str) and not protocol_order:
            val = _normalize_protocol_order(val)
        body[key] = val

    if protocol_order:
        body["protocolOrder"] = _normalize_protocol_order(protocol_order)

    if "name" not in body or "discoveryType" not in body or "ipAddressList" not in body:
        raise ValueError(
            f"Discovery {rec.get('name', '?')!r} missing name, discoveryType, or ipAddressList"
        )
    return body


def _build_update_body(
    record: dict,
    *,
    discovery_id: str,
    global_credential_id_list: list[str],
    protocol_order: str | None = None,
) -> dict[str, Any]:
    body = _build_create_body(
        record, global_credential_id_list, protocol_order=protocol_order
    )
    body["id"] = str(discovery_id)
    body["discoveryStatus"] = "Inactive"
    body["discoveryCondition"] = record.get("discoveryCondition") or "Complete"
    return body


def _discovery_id_from_task(client, task_id: str) -> str | None:
    task = wait_for_task(client, task_id, timeout=120, poll=2)
    resp = task.get("response") or task
    if not isinstance(resp, dict):
        return None
    progress = resp.get("progress")
    if progress is not None and str(progress).strip().isdigit():
        return str(progress).strip()
    # Some releases embed id in additionalStatusURL or endTime message
    for key in ("additionalStatusURL", "failureReason"):
        val = resp.get(key)
        if isinstance(val, str) and "/discovery/" in val:
            return val.rstrip("/").split("/")[-1]
    return None


def _find_discovery_id_by_name(client, name: str) -> str | None:
    disc = client.discovery
    try:
        count_resp = as_dict(disc.get_count_of_all_discovery_jobs())
        total = count_resp.get("response")
        if not isinstance(total, int) or total <= 0:
            total = 500
        batch = as_dict(disc.get_discoveries_by_range(start_index=1, records_to_return=total))
        for item in batch.get("response") or []:
            if item.get("name") == name:
                return str(item.get("id"))
    except Exception:
        pass
    return None


def delete_all_discoveries(client) -> None:
    """Remove every discovery job on the target CatC."""
    disc = client.discovery
    resp = as_dict(disc.delete_all_discovery())
    task_id = extract_task_id(resp)
    if task_id:
        wait_for_task(client, task_id, timeout=300, poll=3)
    # Confirm empty (best effort)
    for _ in range(10):
        count = as_dict(disc.get_count_of_all_discovery_jobs()).get("response")
        if count == 0:
            return
        time.sleep(2)
    remaining = as_dict(disc.get_count_of_all_discovery_jobs()).get("response")
    if remaining:
        raise RuntimeError(f"{remaining} discovery job(s) still remain after delete_all")


def _existing_names(client) -> set[str]:
    names: set[str] = set()
    disc = client.discovery
    count_resp = as_dict(disc.get_count_of_all_discovery_jobs())
    total = count_resp.get("response")
    if not isinstance(total, int) or total <= 0:
        return names
    batch = as_dict(disc.get_discoveries_by_range(start_index=1, records_to_return=total))
    for item in batch.get("response") or []:
        n = item.get("name")
        if n:
            names.add(n)
    return names


def _set_inactive(
    client,
    *,
    discovery_id: str,
    update_body: dict[str, Any],
) -> None:
    disc = client.discovery
    # Prefer explicit inactive update with full job definition
    disc.updates_discovery_by_id(active_validation=False, **update_body)
    # Verify status when readable
    try:
        detail = as_dict(disc.get_discovery_by_id(id=discovery_id))
        status = (detail.get("response") or {}).get("discoveryStatus")
        if status and status != "Inactive":
            disc.updates_discovery_by_id(
                id=discovery_id,
                discoveryStatus="Inactive",
                active_validation=False,
            )
    except Exception:
        pass


def import_one(
    client,
    record: dict,
    *,
    old_id_to_name: dict[str, str],
    new_name_to_id: dict[str, str],
    dry_run: bool,
    skip_existing: bool,
    existing: set[str],
    protocol_order: str | None = None,
    credential_ids: list[str] | None = None,
) -> dict[str, Any]:
    name = record.get("name") or "?"
    result: dict[str, Any] = {"name": name, "status": "pending"}

    if skip_existing and name in existing:
        result["status"] = "skipped"
        result["reason"] = "already exists on target"
        return result

    if dry_run:
        if credential_ids:
            cred_ids = list(credential_ids)
        else:
            try:
                cred_ids = _map_credential_ids(
                    record,
                    old_id_to_name=old_id_to_name,
                    new_name_to_id=new_name_to_id,
                )
            except ValueError as exc:
                cred_ids = []
                result["credentialWarning"] = str(exc)
        create_body = _build_create_body(
            record, cred_ids, protocol_order=protocol_order
        )
        result["status"] = "dry_run"
        result["payload"] = create_body
        return result

    if credential_ids:
        cred_ids = list(credential_ids)
    else:
        cred_ids = _map_credential_ids(
            record,
            old_id_to_name=old_id_to_name,
            new_name_to_id=new_name_to_id,
        )
    create_body = _build_create_body(
        record, cred_ids, protocol_order=protocol_order
    )

    disc = client.discovery
    # POST creates the job (API always initiates); stop immediately.
    create_kwargs = {
        "name": create_body["name"],
        "discoveryType": create_body["discoveryType"],
        "ipAddressList": create_body["ipAddressList"],
        "globalCredentialIdList": cred_ids,
        "protocolOrder": create_body.get("protocolOrder"),
        "timeout": create_body.get("timeOut"),
        "retry": create_body.get("retryCount"),
        "isAutoCdp": create_body.get("isAutoCdp"),
        "preferredMgmtIPMethod": create_body.get("preferredMgmtIPMethod"),
        "netconfPort": create_body.get("netconfPort"),
        "cdpLevel": create_body.get("cdpLevel"),
        "lldpLevel": create_body.get("lldpLevel"),
        "userNameList": create_body.get("userNameList"),
        "enablePasswordList": (
            [create_body["enablePasswordList"]]
            if isinstance(create_body.get("enablePasswordList"), str)
            else create_body.get("enablePasswordList")
        ),
        "passwordList": (
            [create_body["passwordList"]]
            if isinstance(create_body.get("passwordList"), str)
            else create_body.get("passwordList")
        ),
        "ipFilterList": (
            [create_body["ipFilterList"]]
            if isinstance(create_body.get("ipFilterList"), str)
            else create_body.get("ipFilterList")
        ),
        "snmpROCommunity": create_body.get("snmpRoCommunity"),
        "snmpRWCommunity": create_body.get("snmpRwCommunity"),
        "snmpROCommunityDesc": create_body.get("snmpRoCommunityDesc"),
        "snmpRWCommunityDesc": create_body.get("snmpRwCommunityDesc"),
        "snmpUserName": create_body.get("snmpUserName"),
        "snmpMode": create_body.get("snmpMode"),
        "snmpAuthProtocol": create_body.get("snmpAuthProtocol"),
        "snmpPrivProtocol": create_body.get("snmpPrivProtocol"),
        "snmpAuthPassphrase": create_body.get("snmpAuthPassphrase"),
        "snmpPrivPassphrase": create_body.get("snmpPrivPassphrase"),
        "active_validation": False,
    }
    create_kwargs = {k: v for k, v in create_kwargs.items() if v is not None}

    post_resp = as_dict(disc.start_discovery(**create_kwargs))
    task_id = extract_task_id(post_resp)
    discovery_id: str | None = None
    if task_id:
        try:
            discovery_id = _discovery_id_from_task(client, task_id)
        except Exception as exc:
            result["taskWarning"] = str(exc)

    if not discovery_id:
        time.sleep(2)
        discovery_id = _find_discovery_id_by_name(client, name)

    if not discovery_id:
        result["status"] = "error"
        result["error"] = "Could not resolve discovery id after create"
        result["postResponse"] = post_resp
        return result

    update_body = _build_update_body(
        record,
        discovery_id=discovery_id,
        global_credential_id_list=cred_ids,
        protocol_order=protocol_order,
    )
    try:
        _set_inactive(client, discovery_id=discovery_id, update_body=update_body)
    except Exception as exc:
        result["status"] = "error"
        result["error"] = f"Created id={discovery_id} but failed to set Inactive: {exc}"
        result["discoveryId"] = discovery_id
        return result

    result["status"] = "imported"
    result["discoveryId"] = discovery_id
    result["taskId"] = task_id
    existing.add(name)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Import discovery jobs onto NEW CatC (left Inactive, not running)"
    )
    parser.add_argument(
        "-i",
        "--input",
        default="exports/old_catc_discoveries.json",
        help="Export JSON from export_discoveries.py",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print payloads only; do not call NEW CatC",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Create even if a discovery with the same name already exists",
    )
    parser.add_argument(
        "-o",
        "--report",
        default="exports/new_catc_discoveries_import.json",
        help="Write import results JSON here",
    )
    parser.add_argument(
        "--ensure-credentials",
        action="store_true",
        help="Create CLI/SNMP/NETCONF global credentials on NEW from DISCOVERY_* env vars",
    )
    parser.add_argument(
        "--attach-env-credentials",
        action="store_true",
        help="Attach the DISCOVERY_* credentials to every imported job",
    )
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="Delete all discovery jobs on NEW CatC before importing",
    )
    parser.add_argument(
        "--protocol-order",
        default=None,
        metavar="ORDER",
        help=f'Override protocol order (default with --recreate: {DEFAULT_PROTOCOL_ORDER})',
    )
    args = parser.parse_args()

    with open(args.input, encoding="utf-8") as f:
        bundle = json.load(f)

    discoveries = bundle.get("discoveries") or []
    if not discoveries:
        print("No discoveries in input file.", file=sys.stderr)
        return 1

    old_id_to_name = bundle.get("global_credential_id_to_name") or {}

    protocol_order = args.protocol_order
    if args.recreate and not protocol_order:
        protocol_order = DEFAULT_PROTOCOL_ORDER

    print("Connecting to NEW CatC...")
    client = get_client(use_target=True)
    if not args.dry_run or args.ensure_credentials:
        print("Ensuring global credentials on NEW CatC...")
        ensure_global_credentials(client, dry_run=args.dry_run)
    new_name_to_id = _credential_name_to_id(client)
    print(f"Target credentials mapped: {', '.join(sorted(new_name_to_id.keys()))}")
    env_credential_ids: list[str] | None = None
    if args.attach_env_credentials:
        env_names = [
            _required_env("DISCOVERY_CLI_CRED_NAME"),
            _required_env("DISCOVERY_SNMP_RO_CRED_NAME"),
            _required_env("DISCOVERY_SNMP_RW_CRED_NAME"),
        ]
        netconf_name = _required_env("DISCOVERY_NETCONF_CRED_NAME")
        if netconf_name in new_name_to_id:
            env_names.append(netconf_name)
        elif "defaultNetConfPort" in new_name_to_id:
            print(
                f"NETCONF credential {netconf_name!r} was not created. "
                "The cluster already has defaultNetConfPort; that credential will be attached."
            )
            env_names.append("defaultNetConfPort")
        else:
            env_names.append(netconf_name)
        missing = [name for name in env_names if name not in new_name_to_id]
        if missing and not args.dry_run:
            raise ValueError(
                "Credential(s) from .env were not created on NEW CatC: " + ", ".join(missing)
            )
        env_credential_ids = [new_name_to_id[name] for name in env_names if name in new_name_to_id]
        print("Attaching credentials: " + ", ".join(env_names))

    if args.recreate and not args.dry_run:
        print("Deleting all existing discovery jobs on NEW CatC...")
        delete_all_discoveries(client)
        print("All discovery jobs removed.")

    if protocol_order:
        print(f"Protocol order: {protocol_order}")

    existing = _existing_names(client) if not args.dry_run else set()
    skip_existing = not args.force and not args.recreate

    results: list[dict] = []
    ok = fail = skip = 0

    for i, record in enumerate(discoveries, 1):
        name = record.get("name", "?")
        print(f"[{i}/{len(discoveries)}] {name} ... ", end="", flush=True)
        try:
            row = import_one(
                client,
                record,
                old_id_to_name=old_id_to_name,
                new_name_to_id=new_name_to_id,
                dry_run=args.dry_run,
                skip_existing=skip_existing,
                existing=existing,
                protocol_order=protocol_order,
                credential_ids=env_credential_ids,
            )
        except Exception as exc:
            row = {"name": name, "status": "error", "error": str(exc)}
        results.append(row)
        st = row.get("status")
        if st == "imported":
            ok += 1
            print(f"OK (id={row.get('discoveryId')}, Inactive)")
        elif st == "skipped":
            skip += 1
            print("SKIP (exists)")
        elif st == "dry_run":
            ok += 1
            print("DRY-RUN")
        else:
            fail += 1
            print(f"FAIL — {row.get('error', st)}")

    report = {
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "target": getattr(client, "base_url", ""),
        "source_file": args.input,
        "recreate": args.recreate,
        "protocol_order": protocol_order,
        "summary": {
            "total": len(discoveries),
            "imported": ok,
            "skipped": skip,
            "failed": fail,
        },
        "results": results,
    }
    with open(args.report, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print("")
    print(
        f"Done: {ok} imported, {skip} skipped, {fail} failed "
        f"(of {len(discoveries)}). Report: {args.report}"
    )
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
