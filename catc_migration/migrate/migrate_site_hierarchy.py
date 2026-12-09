"""
Copy area, building, and floor records from OLD Catalyst Center to NEW.

Floor map images, devices, and network settings are not copied.
The Global site already exists on every cluster and is skipped.

Example:
  py -m catc_migration.migrate.migrate_site_hierarchy --dry-run
  py -m catc_migration.migrate.migrate_site_hierarchy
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

RF_MODELS = {
    "Free Space",
    "Outdoor Open Space",
    "Cubes And Walled Offices",
    "Indoor High Ceiling",
    "Drywall Office Only",
}
DEFAULT_RF = "Drywall Office Only"


def _namespace(site: dict, name: str) -> dict:
    for item in site.get("additionalInfo") or []:
        if isinstance(item, dict) and item.get("nameSpace") == name:
            attrs = item.get("attributes") or {}
            if isinstance(attrs, dict):
                return attrs
    return {}


def _num(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parent(hierarchy: str) -> str:
    parts = [p for p in hierarchy.split("/") if p]
    return "/".join(parts[:-1])


def site_payload(site: dict) -> dict | None:
    hierarchy = (site.get("siteNameHierarchy") or "").strip()
    if not hierarchy or hierarchy == "Global":
        return None
    location = _namespace(site, "Location")
    kind = (location.get("type") or "").strip().lower()
    if kind not in {"area", "building", "floor"}:
        return None

    body = {
        "name": site.get("name"),
        "parentNameHierarchy": _parent(hierarchy),
        "type": kind,
    }
    if kind == "building":
        body["address"] = location.get("address") or "Unknown"
        if location.get("country"):
            body["country"] = location["country"]
        body["latitude"] = _num(location.get("latitude"), 0.0)
        body["longitude"] = _num(location.get("longitude"), 0.0)
    elif kind == "floor":
        geometry = _namespace(site, "mapGeometry")
        summary = _namespace(site, "mapsSummary")
        rf = summary.get("rfModel") or DEFAULT_RF
        if rf not in RF_MODELS:
            rf = DEFAULT_RF
        body["rfModel"] = rf
        body["width"] = _num(geometry.get("width"), 100.0)
        body["length"] = _num(geometry.get("length"), 100.0)
        body["height"] = _num(geometry.get("height"), 10.0)
        body["floorNumber"] = _int(summary.get("floorIndex"), 1)
        body["unitsOfMeasure"] = "feet"
    return body


def _existing_hierarchies(client) -> set[str]:
    found: set[str] = set()
    offset = 1
    while True:
        page = response_list(client.site_design.get_sites(offset=offset, limit=500))
        if not page:
            break
        for site in page:
            path = site.get("nameHierarchy") or site.get("siteNameHierarchy")
            if path:
                found.add(path)
        if len(page) < 500:
            break
        offset += 500
    return found


def _create_batch(client, batch: list[dict]) -> None:
    result = client.site_design.create_sites(payload=batch, active_validation=False)
    task_id = extract_task_id(result)
    if not task_id:
        print(f"  create response: {json.dumps(as_dict(result), default=str)[:500]}")
        return
    wait_for_task(client, task_id, timeout=600)
    print(f"  task {task_id} completed ({len(batch)} site(s))")


def copy_hierarchy(*, dry_run: bool, output: Path) -> int:
    print("Reading site hierarchy from OLD CatC...")
    old = get_client(prefix="OLD")
    sites = response_list(old.sites.get_site())
    payloads = []
    for site in sites:
        body = site_payload(site)
        if body:
            hierarchy = site.get("siteNameHierarchy")
            payloads.append((hierarchy, body))
    payloads.sort(key=lambda item: (item[0].count("/"), item[0]))

    output.parent.mkdir(parents=True, exist_ok=True)
    bundle = {
        "format_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "site_count": len(sites),
        "create_count": len(payloads),
        "sites": [{"hierarchy": h, "payload": body} for h, body in payloads],
    }
    output.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    print(f"Saved {len(payloads)} site record(s) to {output}")

    print("Reading site hierarchy from NEW CatC...")
    new = get_client(prefix="NEW")
    existing = _existing_hierarchies(new)
    missing = [(h, body) for h, body in payloads if h not in existing]
    print(f"NEW already has {len(existing)} site path(s); {len(missing)} to create")
    if not missing:
        print("Site hierarchy already matches.")
        return 0
    if dry_run:
        for hierarchy, body in missing[:30]:
            print(f"  [{body['type']}] {hierarchy}")
        if len(missing) > 30:
            print(f"  ... and {len(missing) - 30} more")
        return 0

    batch: list[dict] = []
    batch_depth = None
    created = 0
    for hierarchy, body in missing:
        depth = hierarchy.count("/")
        if batch and (depth != batch_depth or len(batch) >= 50):
            print(f"Creating {len(batch)} site(s) at depth {batch_depth}...")
            _create_batch(new, batch)
            created += len(batch)
            batch = []
            time.sleep(1)
        batch.append(body)
        batch_depth = depth
    if batch:
        print(f"Creating {len(batch)} site(s) at depth {batch_depth}...")
        _create_batch(new, batch)
        created += len(batch)

    after = _existing_hierarchies(new)
    still_missing = [h for h, _ in payloads if h not in after]
    print(f"Created batches covering {created} site(s). NEW now has {len(after)} path(s).")
    if still_missing:
        print(f"{len(still_missing)} path(s) still missing. First 20:", file=sys.stderr)
        for hierarchy in still_missing[:20]:
            print(f"  {hierarchy}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Copy site hierarchy OLD CatC -> NEW CatC")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "-o",
        "--output",
        default="exports/site_hierarchy.json",
        help="Export JSON written before create",
    )
    args = parser.parse_args()
    try:
        return copy_hierarchy(dry_run=args.dry_run, output=Path(args.output))
    except Exception as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
