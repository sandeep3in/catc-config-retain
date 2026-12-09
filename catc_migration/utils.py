"""Shared helpers for Catalyst Center fabric site export/import."""

from __future__ import annotations

import json
import time
from typing import Any

STRIP_KEYS = frozenset({"id", "instanceTenantId", "createTime", "lastUpdateTime"})


def as_dict(obj: Any) -> dict:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    try:
        return dict(obj)
    except (TypeError, ValueError):
        return {}


def response_list(obj: Any) -> list:
    d = as_dict(obj)
    r = d.get("response")
    if isinstance(r, list):
        return r
    if isinstance(r, dict):
        for key in ("fabricSites", "sites", "values", "virtualNetworks"):
            v = r.get(key)
            if isinstance(v, list):
                return v
    if isinstance(obj, list):
        return obj
    return []


def strip_record(record: dict, extra: set[str] | None = None) -> dict:
    drop = STRIP_KEYS | (extra or set())
    return {k: v for k, v in record.items() if k not in drop and v is not None}


def find_site_by_hierarchy(client, hierarchy: str) -> dict | None:
    hierarchy = hierarchy.strip().rstrip("/")
    for site in response_list(client.sites.get_site()):
        path = (site.get("siteNameHierarchy") or site.get("name") or "").strip()
        if path == hierarchy:
            return site
    return None


def find_fabric_site(client, *, site_id: str | None = None, hierarchy: str | None = None) -> dict | None:
    sda = client.sda
    if site_id:
        for fs in response_list(sda.get_fabric_sites(site_id=site_id)):
            if fs.get("siteId") == site_id:
                return fs
    if hierarchy:
        site = find_site_by_hierarchy(client, hierarchy)
        if site:
            sid = site.get("id")
            for fs in response_list(sda.get_fabric_sites(site_id=sid)):
                if fs.get("siteId") == sid:
                    return fs
    return None


def wait_for_task(client, task_id: str, *, timeout: int = 300, poll: int = 3) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        try:
            last = as_dict(client.task.get_task_by_id(task_id))
        except Exception:
            try:
                last = as_dict(client._session.get(f"/dna/intent/api/v1/task/{task_id}"))
            except Exception as exc:
                raise RuntimeError(f"Failed to poll task {task_id}: {exc}") from exc
        resp = last.get("response") or last
        if not isinstance(resp, dict):
            time.sleep(poll)
            continue
        if resp.get("isError") is True:
            raise RuntimeError(f"Task {task_id} failed: {json.dumps(last, default=str)[:500]}")
        progress = resp.get("progress")
        if progress in ("100", 100) or resp.get("endTime"):
            return last
        time.sleep(poll)
    raise TimeoutError(f"Task {task_id} timed out: {json.dumps(last, default=str)[:500]}")


def extract_task_id(result: Any) -> str | None:
    d = as_dict(result)
    for key in ("response", "taskId"):
        val = d.get(key)
        if isinstance(val, dict) and val.get("taskId"):
            return val["taskId"]
        if isinstance(val, str):
            return val
    return d.get("taskId")


def normalize_hierarchy(site_name: str | None, site_hierarchy: str | None) -> str:
    """Return a Global/... site path from a short name or a full hierarchy."""
    if site_hierarchy:
        h = site_hierarchy.strip().rstrip("/")
        if not h.startswith("Global/"):
            h = f"Global/{h.lstrip('/')}"
        return h
    if site_name:
        name = site_name.strip().strip("/")
        if name.lower().startswith("global/"):
            return name
        return f"Global/{name}"
    raise ValueError("Provide --site-hierarchy or --site-name")


def pool_names_on_target(client, names: set[str]) -> set[str]:
    session = client._session
    found: set[str] = set()
    for ep in (
        "/dna/intent/api/v1/ipam/siteIpAddressPools",
        "/dna/intent/api/v1/global-pool",
    ):
        try:
            for item in response_list(session.get(ep)):
                n = item.get("name") or item.get("ipPoolName") or item.get("groupName")
                if n in names:
                    found.add(n)
        except Exception:
            pass
    return found
