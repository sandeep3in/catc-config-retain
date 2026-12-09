"""
Export fabric site from OLD CatC and import onto NEW CatC in one step.

Example:
  py -m catc_migration.migrate.migrate_fabric_site --site-name sanjose
  py -m catc_migration.migrate.migrate_fabric_site --site-hierarchy Global/sanjose --dry-run
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.export.export_fabric_site import export_fabric_site
from catc_migration.utils import normalize_hierarchy
from catc_migration.importer.import_fabric_site import import_fabric_site


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Migrate SD-Access fabric site OLD CatC -> NEW CatC"
    )
    parser.add_argument("--site-name", help="Site name under Global/, e.g. sanjose")
    parser.add_argument("--site-hierarchy", help="Full hierarchy, e.g. Global/sanjose")
    parser.add_argument(
        "-o",
        "--output",
        default="exports/sanjose_fabric.json",
        help="Intermediate export JSON path",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--include-devices", action="store_true")
    parser.add_argument("--skip-pools", action="store_true")
    parser.add_argument("--skip-anycast", action="store_true")
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Only export from OLD CatC; do not import",
    )
    parser.add_argument(
        "--import-only",
        metavar="FILE",
        help="Only import from existing export JSON",
    )
    args = parser.parse_args()

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.import_only:
        import json

        with open(args.import_only, encoding="utf-8") as f:
            bundle = json.load(f)
        print(f"Importing from {args.import_only} onto NEW CatC...")
        client = get_client(prefix="NEW", use_target=True)
        import_fabric_site(
            client,
            bundle,
            dry_run=args.dry_run,
            include_devices=args.include_devices,
            skip_pools=args.skip_pools,
            skip_anycast=args.skip_anycast,
        )
        return 0

    try:
        hierarchy = normalize_hierarchy(args.site_name, args.site_hierarchy)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(f"Exporting {hierarchy} from OLD CatC...")
    old_client = get_client(prefix="OLD")
    bundle = export_fabric_site(old_client, hierarchy)

    import json

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(bundle, f, indent=2)
    print(f"Saved export to {out_path}")

    if args.export_only:
        return 0

    print("Importing onto NEW CatC...")
    new_client = get_client(prefix="NEW", use_target=True)
    import_fabric_site(
        new_client,
        bundle,
        dry_run=args.dry_run,
        include_devices=args.include_devices,
        skip_pools=args.skip_pools,
        skip_anycast=args.skip_anycast,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
