"""
Export border node BGP configuration from OLD Catalyst Center and print to console.

Example:
  py -m catc_migration.export.export_border_bgp --site-name sanjose
  py -m catc_migration.export.export_border_bgp --site-hierarchy Global/sanjose -o exports/sanjose_border_bgp.json
"""

from __future__ import annotations

import argparse
import sys

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.border_bgp import export_border_bgp_to_file
from catc_migration.client import get_client
from catc_migration.utils import find_fabric_site, find_site_by_hierarchy, normalize_hierarchy


def main() -> int:
    parser = argparse.ArgumentParser(description="Export border node BGP config from OLD CatC")
    parser.add_argument("--site-name", help="Site under Global/, e.g. sanjose")
    parser.add_argument("--site-hierarchy", help="Full hierarchy, e.g. Global/sanjose")
    parser.add_argument(
        "-o",
        "--output",
        default="exports/sanjose_border_bgp.json",
        help="Output JSON path",
    )
    parser.add_argument(
        "--no-print",
        action="store_true",
        help="Do not print BGP summary to console",
    )
    parser.add_argument(
        "--target",
        action="store_true",
        help="Read from NEW CatC instead of OLD",
    )
    args = parser.parse_args()

    try:
        hierarchy = normalize_hierarchy(args.site_name, args.site_hierarchy)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1

    prefix = "NEW" if args.target else "OLD"
    print(f"Connecting to {prefix} CatC for border BGP export ({hierarchy})...")

    try:
        client = get_client(prefix=prefix, use_target=args.target)
        site = find_site_by_hierarchy(client, hierarchy)
        if not site:
            raise ValueError(f"Site not found: {hierarchy}")
        fs = find_fabric_site(client, site_id=site["id"], hierarchy=hierarchy)
        if not fs:
            raise ValueError(f"No fabric site on {hierarchy}")
        export_border_bgp_to_file(
            client,
            fabric_id=fs["id"],
            site_hierarchy=hierarchy,
            output_path=args.output,
            print_console=not args.no_print,
        )
    except Exception as exc:
        print("Export failed:", exc, file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
