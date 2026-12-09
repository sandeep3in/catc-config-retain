"""
List fabric SSID membership for Global/sanjose and profile sanjose-1 on NEW CatC.

Example:
  py -m catc_migration.export.list_fabric_ssids
"""

from __future__ import annotations

import json

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from catc_migration.client import get_client
from catc_migration.utils import as_dict, find_fabric_site, response_list


def main() -> int:
    c = get_client(use_target=True)
    fab = find_fabric_site(c, hierarchy="Global/sanjose")
    if not fab:
        print("Fabric Global/sanjose not found")
        return 1
    fid = fab["id"]
    print(f"Fabric: Global/sanjose ({fid})\n")

    prof = response_list(c.wireless.get_wireless_profile(profile_name="sanjose-1"))
    if prof:
        pd = prof[0].get("profileDetails") or prof[0]
        print("=== sanjose-1 wireless profile ===")
        for s in pd.get("ssidDetails") or []:
            print(
                f"  {s.get('name'):<24} fabric_enabled={s.get('enableFabric')}  "
                f"interface={s.get('interfaceName') or '-'}"
            )

    print("\n=== Enterprise SSID fabric flags ===")
    for s in pd.get("ssidDetails") or [] if prof else []:
        name = s.get("name")
        items = response_list(c.wireless.get_enterprise_ssid(ssid_name=name))
        if items:
            d = (items[0].get("ssidDetails") or [items[0]])[0]
            print(
                f"  {name:<24} isFabric={d.get('isFabric')}  "
                f"enabled={d.get('isEnabled')}  security={d.get('securityLevel')}"
            )

    print("\n=== Fabric VLAN / SSID mapping ===")
    try:
        mapped = as_dict(
            c.fabric_wireless.retrieve_the_vlans_and_ssids_mapped_to_the_vlan_within_a_fabric_site(
                fabric_id=fid
            )
        )
        rows = response_list(mapped) or (mapped.get("response") or [])
        if isinstance(rows, dict):
            rows = rows.get("vlanToSSIDMappings") or rows.get("values") or [rows]
        if not rows:
            print("  (no vlan-ssid mappings returned)")
        for row in rows:
            if isinstance(row, dict):
                print(json.dumps(row, default=str))
    except Exception as exc:
        print(f"  mapping API: {exc}")

    wlc_items = as_dict(c.devices.get_device_list(hostname="9800-10")).get("response") or []
    if wlc_items:
        wlc_id = wlc_items[0]["id"]
        print("\n=== 9800-10 WLC provisioned SSIDs ===")
        try:
            ssids = response_list(
                c.wireless.get_ssid_details_for_specific_wireless_controller(
                    network_device_id=wlc_id
                )
            )
            if ssids:
                for s in ssids:
                    print(json.dumps(s, default=str))
            else:
                print("  (none returned)")
        except Exception as exc:
            print(f"  {exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
