"""
Export and display SD-Access border node BGP / external connectivity settings.

Uses:
  - GET /dna/intent/api/v1/business/sda/border-device (gets_border_device_detail)
  - GET /dna/intent/api/v1/sda/fabricDevices/layer3Handoffs (IP transit)
  - GET /dna/intent/api/v1/sda/transitNetworks
"""

from __future__ import annotations

import json
from typing import Any

from catc_migration.utils import as_dict, response_list, strip_record


def _device_record(client, network_device_id: str) -> dict:
    try:
        items = response_list(
            client._session.get(
                "/dna/intent/api/v1/network-device", params={"id": network_device_id}
            )
        )
        return items[0] if items else {}
    except Exception:
        return {}


def _transit_name_map(client, site_hierarchy: str) -> dict[str, str]:
    sda = client.sda
    out: dict[str, str] = {}
    try:
        for tn in response_list(sda.get_transit_networks(site_name_hierarchy=site_hierarchy)):
            tid = tn.get("id")
            if tid:
                out[tid] = tn.get("name") or tid
    except Exception:
        pass
    return out


def _handoffs_by_device(client, fabric_id: str) -> dict[str, list[dict]]:
    sda = client.sda
    by_dev: dict[str, list[dict]] = {}
    try:
        handoffs = response_list(
            sda.get_fabric_devices_layer3_handoffs_with_ip_transit(fabric_id=fabric_id)
        )
    except Exception:
        return by_dev
    for h in handoffs:
        nid = h.get("networkDeviceId")
        if nid:
            by_dev.setdefault(nid, []).append(h)
    return by_dev


def _summarize_border_device(
    border_detail: dict,
    device_info: dict,
    fabric_device: dict,
    intent_handoffs: list[dict],
    transit_names: dict[str, str],
) -> dict:
    """Build a reusable, import-friendly BGP summary for one border node."""
    ds = border_detail.get("deviceSettings") or {}
    hostname = device_info.get("hostname") or border_detail.get("name") or "unknown"
    mgmt_ip = device_info.get("managementIpAddress") or ""

    bgp_global = strip_record(
        {
            "hostname": hostname,
            "managementIpAddress": mgmt_ip,
            "networkDeviceId": border_detail.get("networkDeviceId")
            or fabric_device.get("networkDeviceId"),
            "externalDomainRoutingProtocol": ds.get("externalDomainRoutingProtocol"),
            "internalDomainProtocolNotation": ds.get("internalDomainProtocolNotation"),
            "internalAutonomousSystemNumber": ds.get("internalDomainProtocolNumber"),
            "externalConnectivityIpPool": ds.get("externalConnectivityIpPool"),
            "prependAutonomousSystemCount": ds.get("prependASCount"),
            "borderPriority": ds.get("priority"),
            "nodeType": ds.get("nodeType"),
            "dhcpEnabled": ds.get("dhcpEnabled"),
            "isMulticastOverTransitEnabled": ds.get("isMulticastOverTransitEnabled"),
            "deviceRoles": fabric_device.get("deviceRoles"),
            "borderDeviceSettings": fabric_device.get("borderDeviceSettings"),
        }
    )

    # Index intent handoffs by id for VN names and transit IDs
    handoff_by_id = {h.get("id"): h for h in intent_handoffs if h.get("id")}

    external_sessions: list[dict] = []
    for ext in ds.get("extConnectivitySettings") or []:
        ext_as = ext.get("externalDomainProtocolNumber")
        iface = ext.get("interfaceUuid")
        conn_type = ext.get("connectivityType")
        for lh in ext.get("l3Handoff") or []:
            hid = lh.get("id")
            intent = handoff_by_id.get(hid, {})
            transit_id = intent.get("transitNetworkId")
            session = strip_record(
                {
                    "handoffId": hid,
                    "connectivityType": conn_type,
                    "interfaceName": iface or intent.get("interfaceName"),
                    "externalAutonomousSystemNumber": ext_as,
                    "localAutonomousSystemNumber": ds.get("internalDomainProtocolNumber"),
                    "routingProtocol": ds.get("externalDomainRoutingProtocol") or "BGP",
                    "virtualNetworkName": intent.get("virtualNetworkName"),
                    "vlanId": lh.get("vlanId") or intent.get("vlanId"),
                    "localIpAddress": lh.get("localIpAddress") or intent.get("localIpAddress"),
                    "remoteIpAddress": lh.get("remoteIpAddress") or intent.get("remoteIpAddress"),
                    "remoteIpAddresses": lh.get("remoteIpAddresses"),
                    "localIpv6Address": lh.get("localIpv6Address") or intent.get("localIpv6Address"),
                    "remoteIpv6Address": lh.get("remoteIpv6Address") or intent.get("remoteIpv6Address"),
                    "tcpMssAdjustment": lh.get("tcpMssAdjustment") or intent.get("tcpMssAdjustment"),
                    "transitNetworkId": transit_id,
                    "transitNetworkName": transit_names.get(transit_id or "", transit_id),
                }
            )
            external_sessions.append(session)

    return {
        "bgpGlobal": bgp_global,
        "bgpSessions": external_sessions,
        "borderDeviceDetailRaw": strip_record(
            {
                "name": border_detail.get("name"),
                "networkDeviceId": border_detail.get("networkDeviceId"),
                "deviceSettings": ds,
            },
            extra=set(),
        ),
    }


def fetch_border_bgp_config(
    client,
    *,
    fabric_id: str,
    site_hierarchy: str,
) -> dict[str, Any]:
    """Collect BGP config for all BORDER_NODE devices in a fabric site."""
    sda = client.sda
    fabric_devices = response_list(sda.get_fabric_devices(fabric_id=fabric_id))
    borders = [
        d
        for d in fabric_devices
        if "BORDER_NODE" in (d.get("deviceRoles") or [])
    ]
    transit_names = _transit_name_map(client, site_hierarchy)
    handoffs_by_dev = _handoffs_by_device(client, fabric_id)

    border_nodes: list[dict] = []
    for fd in borders:
        nid = fd.get("networkDeviceId")
        if not nid:
            continue
        dev = _device_record(client, nid)
        mgmt = dev.get("managementIpAddress")
        if not mgmt:
            border_nodes.append(
                {
                    "error": "no management IP",
                    "networkDeviceId": nid,
                    "fabricDevice": fd,
                }
            )
            continue
        try:
            detail = as_dict(sda.gets_border_device_detail(device_management_ip_address=mgmt))
        except Exception as exc:
            border_nodes.append(
                {
                    "error": str(exc),
                    "hostname": dev.get("hostname"),
                    "managementIpAddress": mgmt,
                    "networkDeviceId": nid,
                    "fabricDevice": fd,
                }
            )
            continue

        border_nodes.append(
            _summarize_border_device(
                detail,
                dev,
                fd,
                handoffs_by_dev.get(nid, []),
                transit_names,
            )
        )

    return {
        "site_hierarchy": site_hierarchy,
        "fabric_id": fabric_id,
        "transit_networks": [
            strip_record(tn, {"id"})
            | {"id": tn.get("id"), "name": tn.get("name")}
            for tn in response_list(
                sda.get_transit_networks(site_name_hierarchy=site_hierarchy)
            )
        ],
        "border_nodes": border_nodes,
    }


def print_border_bgp_console(bgp_bundle: dict) -> None:
    """Print human-readable BGP summary to stdout."""
    print("")
    print("=" * 72)
    print(f"Border node BGP config — {bgp_bundle.get('site_hierarchy', '?')}")
    print(f"Fabric ID: {bgp_bundle.get('fabric_id', '?')}")
    print("=" * 72)

    for tn in bgp_bundle.get("transit_networks") or []:
        ip = tn.get("ipTransitSettings") or {}
        if ip.get("routingProtocolName") == "BGP":
            print(
                f"  Transit: {tn.get('name')} — BGP AS {ip.get('autonomousSystemNumber')}"
            )

    for node in bgp_bundle.get("border_nodes") or []:
        if node.get("error"):
            print(f"\n--- Border (ERROR) {node.get('hostname', node.get('networkDeviceId'))} ---")
            print(f"  {node['error']}")
            continue

        g = node.get("bgpGlobal") or {}
        print(f"\n--- Border: {g.get('hostname')} ({g.get('managementIpAddress')}) ---")
        print(f"  Roles: {', '.join(g.get('deviceRoles') or [])}")
        print(f"  Internal AS: {g.get('internalAutonomousSystemNumber')} ({g.get('internalDomainProtocolNotation')})")
        print(f"  External routing protocol: {g.get('externalDomainRoutingProtocol')}")
        print(f"  Border priority: {g.get('borderPriority')}")
        print(f"  Prepend AS count: {g.get('prependAutonomousSystemCount')}")
        print(f"  Default exit: {(g.get('borderDeviceSettings') or {}).get('layer3Settings', {}).get('isDefaultExit')}")
        print(f"  Import external routes: {(g.get('borderDeviceSettings') or {}).get('layer3Settings', {}).get('importExternalRoutes')}")

        sessions = node.get("bgpSessions") or []
        if not sessions:
            print("  (no L3 BGP handoff sessions)")
            continue

        print(f"  BGP sessions ({len(sessions)}):")
        for i, s in enumerate(sessions, 1):
            print(f"    [{i}] VN: {s.get('virtualNetworkName')}")
            print(f"        Interface: {s.get('interfaceName')}")
            print(f"        Transit: {s.get('transitNetworkName')} (peer AS {s.get('externalAutonomousSystemNumber')})")
            print(f"        Local AS / Remote AS: {s.get('localAutonomousSystemNumber')} / {s.get('externalAutonomousSystemNumber')}")
            print(f"        VLAN: {s.get('vlanId')}")
            print(f"        Local IP:  {s.get('localIpAddress')}")
            print(f"        Remote IP: {s.get('remoteIpAddress')}")
            if s.get("tcpMssAdjustment") not in (None, 0):
                print(f"        TCP MSS: {s.get('tcpMssAdjustment')}")

    print("")
    print("=" * 72)


def export_border_bgp_to_file(
    client,
    *,
    fabric_id: str,
    site_hierarchy: str,
    output_path: str,
    print_console: bool = True,
) -> dict:
    bundle = fetch_border_bgp_config(
        client, fabric_id=fabric_id, site_hierarchy=site_hierarchy
    )
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(bundle, f, indent=2)
    if print_console:
        print_border_bgp_console(bundle)
        print(f"\nSaved border BGP config to {output_path}")
    return bundle
