#!/usr/bin/env python3
"""Local TCG stock & restock monitor (stdlib only, no network calls)."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import unquote, urlsplit


OUT_OF_STOCK_TERMS = (
    "out of stock",
    "out_of_stock",
    "out-of-stock",
    "sold out",
    "sold_out",
    "sold-out",
    "unavailable",
    "notify me",
    "not in stock",
    "backorder",
    "backordered",
    "coming soon",
)

IN_STOCK_TERMS = (
    "in stock",
    "in_stock",
    "in-stock",
    "available",
    "add to cart",
    "buy now",
    "pre-order",
    "preorder",
    "pre order",
)

AVAILABILITY_RANK = {
    "in_stock": 2,
    "out_of_stock": 1,
    "unknown": 0,
}

_WHITESPACE_RE = re.compile(r"\s+")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def resolve_path(config_path: Path, rel_or_abs: str) -> Path:
    """Resolve a path relative to targets.json's directory when not absolute."""
    candidate = Path(rel_or_abs)
    if candidate.is_absolute():
        return candidate
    return config_path.resolve().parent / candidate


def normalize_handle(url_or_handle: str) -> str:
    """Normalize a Shopify product URL or handle to a lowercased unquoted handle."""
    if not url_or_handle or not isinstance(url_or_handle, str):
        raise ValueError("Product URL or handle must be a non-empty string")
    raw = url_or_handle.strip()
    if not raw:
        raise ValueError("Product URL or handle must be a non-empty string")

    split = urlsplit(raw)
    path = split.path or ""
    segments = [seg for seg in path.split("/") if seg]
    if not segments:
        raise ValueError(f"Could not extract handle from: {url_or_handle!r}")

    lower_segments = [seg.lower() for seg in segments]
    if "products" in lower_segments:
        idx = lower_segments.index("products")
        if idx + 1 >= len(segments):
            raise ValueError(f"Missing product handle after /products/ in: {url_or_handle!r}")
        chosen = segments[idx + 1]
    else:
        chosen = segments[-1]

    handle = unquote(chosen).strip().lower()
    if not handle:
        raise ValueError(f"Normalized handle is empty for: {url_or_handle!r}")
    return handle


def normalize_availability(raw: Optional[str]) -> str:
    """Normalize raw availability text into in_stock, out_of_stock, or unknown."""
    if raw is None:
        return "unknown"
    text = _WHITESPACE_RE.sub(" ", str(raw).strip().lower())
    if not text:
        return "unknown"

    # Check out-of-stock terms first so phrases like "not in stock" or
    # "unavailable - notify me" never match "in stock" / "available".
    for term in OUT_OF_STOCK_TERMS:
        if term in text:
            return "out_of_stock"

    for term in IN_STOCK_TERMS:
        if term in text:
            return "in_stock"

    return "unknown"


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive advisory lock using fcntl.flock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON via temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_config(config_path: Path) -> Dict[str, Any]:
    cfg = load_json(config_path)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("targets"), list):
        raise ValueError(f"Invalid config structure in {config_path}")
    return cfg


def load_health(health_path: Path) -> Dict[str, Any]:
    if not health_path.exists():
        return {"updated_at": None, "targets": {}}
    data = load_json(health_path)
    if not isinstance(data, dict):
        return {"updated_at": None, "targets": {}}
    if not isinstance(data.get("targets"), dict):
        data["targets"] = {}
    return data


def _extract_entries(input_data: Any) -> Dict[str, Dict[str, Any]]:
    """Accept either {"targets": {id: entry}} or [{target_id: id, ...}]."""
    entries: Dict[str, Dict[str, Any]] = {}
    if isinstance(input_data, dict) and isinstance(input_data.get("targets"), dict):
        for target_id, entry in input_data["targets"].items():
            if not isinstance(entry, dict):
                entries[str(target_id)] = {"error": "Invalid target entry (expected object)"}
            else:
                entries[str(target_id)] = entry
        return entries

    if isinstance(input_data, list):
        for entry in input_data:
            if not isinstance(entry, dict):
                continue
            target_id = entry.get("target_id") or entry.get("id")
            if target_id:
                entries[str(target_id)] = entry
        return entries

    raise ValueError("Input must be {'targets': {...}} or a list of target result objects")


def _normalize_item(raw_item: Dict[str, Any], default_site: str, base_url: str) -> Dict[str, Any]:
    if not isinstance(raw_item, dict):
        raise ValueError("Each item must be a JSON object")

    raw_url = raw_item.get("url") or raw_item.get("handle")
    handle = normalize_handle(str(raw_url)) if raw_url is not None else ""
    if not handle:
        raise ValueError("Item missing url/handle")

    url = str(raw_item.get("url") or "").strip()
    if url.startswith("/") and base_url:
        url = base_url.rstrip("/") + url
    elif not url and base_url:
        url = f"{base_url.rstrip('/')}/products/{handle}"

    title = str(raw_item.get("title") or handle).strip()
    price = str(raw_item.get("price") or "").strip() or None
    availability_raw = raw_item.get("availability")
    availability = normalize_availability(
        availability_raw if availability_raw is not None else raw_item.get("status")
    )

    return {
        "handle": handle,
        "title": title,
        "url": url,
        "price": price,
        "availability": availability,
        "site": default_site,
    }


def _dedupe_items(
    raw_items: List[Dict[str, Any]],
    default_site: str,
    base_url: str,
) -> Dict[str, Dict[str, Any]]:
    deduped: Dict[str, Dict[str, Any]] = {}
    for raw_item in raw_items:
        item = _normalize_item(raw_item, default_site, base_url)
        handle = item["handle"]
        existing = deduped.get(handle)
        if existing is None:
            deduped[handle] = item
        else:
            if AVAILABILITY_RANK[item["availability"]] > AVAILABILITY_RANK[existing["availability"]]:
                existing["availability"] = item["availability"]
            if not existing.get("price") and item.get("price"):
                existing["price"] = item["price"]
            if existing.get("title") == handle and item.get("title") != handle:
                existing["title"] = item["title"]
            if not existing.get("url") and item.get("url"):
                existing["url"] = item["url"]
    return deduped


def _record_target_error(
    health_targets: Dict[str, Any],
    target_id: str,
    error_message: str,
    run_at: str,
) -> int:
    t_health = health_targets.get(target_id)
    if not isinstance(t_health, dict):
        t_health = {"consecutive_errors": 0}
    consecutive = int(t_health.get("consecutive_errors", 0)) + 1
    t_health["consecutive_errors"] = consecutive
    t_health["last_error"] = error_message
    t_health["last_error_at"] = run_at
    health_targets[target_id] = t_health
    return consecutive


def _record_target_success(
    health_targets: Dict[str, Any],
    target_id: str,
    run_at: str,
) -> None:
    t_health = health_targets.get(target_id)
    if not isinstance(t_health, dict):
        t_health = {}
    t_health["consecutive_errors"] = 0
    t_health["last_success_at"] = run_at
    t_health["last_error"] = None
    health_targets[target_id] = t_health


def batch_diff(config_path: Path, input_data: Any, allow_init: bool = False) -> Dict[str, Any]:
    """Run batch diff across targets with file locking, error isolation, and atomic writes."""
    config_path = config_path.resolve()
    run_at = utc_now_iso()
    lock_path = config_path.parent / ".monitor.lock"

    with file_lock(lock_path):
        config = load_config(config_path)
        sites_cfg: Dict[str, Any] = config.get("sites") or {}
        targets_by_id: Dict[str, Dict[str, Any]] = {
            str(t["id"]): t for t in config["targets"] if isinstance(t, dict) and t.get("id")
        }

        health_rel = str(config.get("health_file") or "run_health.json")
        health_path = resolve_path(config_path, health_rel)
        health = load_health(health_path)
        health_targets: Dict[str, Any] = health["targets"]

        entries = _extract_entries(input_data)

        restocks: List[Dict[str, Any]] = []
        new_in_stock: List[Dict[str, Any]] = []
        new_other: List[Dict[str, Any]] = []
        target_results: Dict[str, Dict[str, Any]] = {}
        errors: List[Dict[str, Any]] = []

        succeeded = 0
        errored = 0
        initialized_count = 0

        for target_id, entry in entries.items():
            if target_id not in targets_by_id:
                err_msg = f"Unknown target_id: {target_id}"
                errors.append({"target_id": target_id, "error": err_msg})
                errored += 1
                continue

            target_cfg = targets_by_id[target_id]
            target_name = str(target_cfg.get("name") or target_id)
            site_id = str(target_cfg.get("site") or "")
            site_cfg = sites_cfg.get(site_id) or {}
            base_url = str(site_cfg.get("base_url") or "")
            state_path = resolve_path(config_path, str(target_cfg["state_file"]))

            # Check explicit scrape errors first; never modify baseline on error.
            raw_error = entry.get("error")
            if raw_error or entry.get("ok") is False:
                err_msg = str(raw_error or "Target scrape reported ok=false")
                consecutive = _record_target_error(health_targets, target_id, err_msg, run_at)
                errors.append(
                    {
                        "target_id": target_id,
                        "target_name": target_name,
                        "error": err_msg,
                        "consecutive_errors": consecutive,
                    }
                )
                target_results[target_id] = {
                    "target_name": target_name,
                    "ok": False,
                    "error": err_msg,
                    "consecutive_errors": consecutive,
                }
                errored += 1
                continue

            raw_items = entry.get("items")
            if not isinstance(raw_items, list):
                err_msg = "Missing or invalid 'items' list"
                consecutive = _record_target_error(health_targets, target_id, err_msg, run_at)
                errors.append(
                    {
                        "target_id": target_id,
                        "target_name": target_name,
                        "error": err_msg,
                        "consecutive_errors": consecutive,
                    }
                )
                target_results[target_id] = {
                    "target_name": target_name,
                    "ok": False,
                    "error": err_msg,
                    "consecutive_errors": consecutive,
                }
                errored += 1
                continue

            try:
                scraped_items = _dedupe_items(raw_items, site_id, base_url)
            except Exception as exc:
                err_msg = f"Failed to parse items: {exc}"
                consecutive = _record_target_error(health_targets, target_id, err_msg, run_at)
                errors.append(
                    {
                        "target_id": target_id,
                        "target_name": target_name,
                        "error": err_msg,
                        "consecutive_errors": consecutive,
                    }
                )
                target_results[target_id] = {
                    "target_name": target_name,
                    "ok": False,
                    "error": err_msg,
                    "consecutive_errors": consecutive,
                }
                errored += 1
                continue

            if not state_path.exists():
                if not allow_init:
                    err_msg = "Baseline not initialized; pass --allow-init"
                    consecutive = _record_target_error(health_targets, target_id, err_msg, run_at)
                    errors.append(
                        {
                            "target_id": target_id,
                            "target_name": target_name,
                            "error": err_msg,
                            "consecutive_errors": consecutive,
                        }
                    )
                    target_results[target_id] = {
                        "target_name": target_name,
                        "ok": False,
                        "error": err_msg,
                        "consecutive_errors": consecutive,
                    }
                    errored += 1
                    continue

                seeded_items: Dict[str, Dict[str, Any]] = {}
                for handle, item in scraped_items.items():
                    seeded_items[handle] = {
                        "handle": handle,
                        "title": item["title"],
                        "url": item["url"],
                        "price": item["price"],
                        "availability": item["availability"],
                        "first_seen_at": run_at,
                        "last_seen_at": run_at,
                    }
                baseline_payload = {
                    "target_id": target_id,
                    "target_name": target_name,
                    "site": site_id,
                    "url": target_cfg.get("url"),
                    "updated_at": run_at,
                    "items": seeded_items,
                }
                atomic_write_json(state_path, baseline_payload)
                _record_target_success(health_targets, target_id, run_at)
                succeeded += 1
                initialized_count += 1
                target_results[target_id] = {
                    "target_name": target_name,
                    "ok": True,
                    "initialized": True,
                    "seeded_count": len(seeded_items),
                    "scraped_count": len(scraped_items),
                    "restock_count": 0,
                    "new_item_count": 0,
                    "counts": _count_availability(seeded_items),
                }
                continue

            # Existing baseline: diff and retain older off-page items.
            existing_baseline = load_json(state_path)
            old_items: Dict[str, Dict[str, Any]] = {}
            if isinstance(existing_baseline, dict) and isinstance(existing_baseline.get("items"), dict):
                old_items = existing_baseline["items"]

            updated_items: Dict[str, Dict[str, Any]] = {
                k: dict(v) for k, v in old_items.items() if isinstance(v, dict)
            }

            t_restocks: List[Dict[str, Any]] = []
            t_new_in_stock: List[Dict[str, Any]] = []
            t_new_other: List[Dict[str, Any]] = []
            preserved_unknown = 0

            for handle, item in scraped_items.items():
                if handle not in updated_items:
                    record = {
                        "handle": handle,
                        "title": item["title"],
                        "url": item["url"],
                        "price": item["price"],
                        "availability": item["availability"],
                        "first_seen_at": run_at,
                        "last_seen_at": run_at,
                    }
                    updated_items[handle] = record
                    alert = {
                        "target_id": target_id,
                        "target_name": target_name,
                        "site": site_id,
                        "handle": handle,
                        "title": item["title"],
                        "url": item["url"],
                        "price": item["price"],
                        "availability": item["availability"],
                    }
                    if item["availability"] == "in_stock":
                        t_new_in_stock.append(alert)
                    else:
                        t_new_other.append(alert)
                else:
                    old = updated_items[handle]
                    prev_avail = str(old.get("availability") or "unknown")
                    scraped_avail = item["availability"]

                    if scraped_avail == "unknown" and prev_avail in ("in_stock", "out_of_stock"):
                        effective_avail = prev_avail
                        preserved_unknown += 1
                    else:
                        effective_avail = scraped_avail

                    if prev_avail == "out_of_stock" and effective_avail == "in_stock":
                        t_restocks.append(
                            {
                                "target_id": target_id,
                                "target_name": target_name,
                                "site": site_id,
                                "handle": handle,
                                "title": item["title"],
                                "url": item["url"],
                                "price": item["price"],
                                "previous_availability": prev_avail,
                                "availability": effective_avail,
                            }
                        )

                    old["title"] = item["title"] or old.get("title") or handle
                    old["url"] = item["url"] or old.get("url")
                    if item.get("price") is not None:
                        old["price"] = item["price"]
                    old["availability"] = effective_avail
                    old["last_seen_at"] = run_at
                    updated_items[handle] = old

            baseline_payload = {
                "target_id": target_id,
                "target_name": target_name,
                "site": site_id,
                "url": target_cfg.get("url"),
                "updated_at": run_at,
                "items": updated_items,
            }
            atomic_write_json(state_path, baseline_payload)
            _record_target_success(health_targets, target_id, run_at)

            restocks.extend(t_restocks)
            new_in_stock.extend(t_new_in_stock)
            new_other.extend(t_new_other)
            succeeded += 1
            target_results[target_id] = {
                "target_name": target_name,
                "ok": True,
                "initialized": False,
                "scraped_count": len(scraped_items),
                "total_tracked": len(updated_items),
                "restock_count": len(t_restocks),
                "new_in_stock_count": len(t_new_in_stock),
                "new_item_count": len(t_new_in_stock) + len(t_new_other),
                "preserved_unknown_count": preserved_unknown,
                "counts": _count_availability(updated_items),
            }

        health["updated_at"] = run_at
        atomic_write_json(health_path, health)

    return {
        "run_at": run_at,
        "summary": {
            "total_targets": len(entries),
            "succeeded": succeeded,
            "errored": errored,
            "initialized": initialized_count,
            "restock_count": len(restocks),
            "new_in_stock_count": len(new_in_stock),
            "new_item_count": len(new_in_stock) + len(new_other),
        },
        "alerts": {
            "restocks": restocks,
            "new_in_stock": new_in_stock,
            "new_other": new_other,
        },
        "targets": target_results,
        "errors": errors,
    }


def _count_availability(items: Dict[str, Any]) -> Dict[str, int]:
    counts = {"in_stock": 0, "out_of_stock": 0, "unknown": 0}
    for item in items.values():
        if not isinstance(item, dict):
            continue
        avail = str(item.get("availability") or "unknown")
        if avail not in counts:
            avail = "unknown"
        counts[avail] += 1
    return counts


def get_status(config_path: Path) -> Dict[str, Any]:
    """Return baseline status and run_health.json metrics for all configured targets."""
    config_path = config_path.resolve()
    config = load_config(config_path)
    health_rel = str(config.get("health_file") or "run_health.json")
    health_path = resolve_path(config_path, health_rel)
    health = load_health(health_path)
    health_targets: Dict[str, Any] = health.get("targets") or {}

    targets_status: List[Dict[str, Any]] = []
    for target_cfg in config["targets"]:
        target_id = str(target_cfg["id"])
        state_path = resolve_path(config_path, str(target_cfg["state_file"]))
        exists = state_path.exists()
        counts = {"in_stock": 0, "out_of_stock": 0, "unknown": 0}
        updated_at: Optional[str] = None
        item_count = 0

        if exists:
            data = load_json(state_path)
            if isinstance(data, dict):
                updated_at = data.get("updated_at")
                items = data.get("items")
                if isinstance(items, dict):
                    item_count = len(items)
                    counts = _count_availability(items)

        t_health = health_targets.get(target_id) or {}
        targets_status.append(
            {
                "id": target_id,
                "name": target_cfg.get("name"),
                "site": target_cfg.get("site"),
                "state_file": str(target_cfg["state_file"]),
                "baseline_exists": exists,
                "updated_at": updated_at,
                "item_count": item_count,
                "counts": counts,
                "consecutive_errors": int(t_health.get("consecutive_errors", 0)),
                "last_success_at": t_health.get("last_success_at"),
                "last_error": t_health.get("last_error"),
                "last_error_at": t_health.get("last_error_at"),
            }
        )

    return {
        "config": str(config_path),
        "health_file": str(health_path),
        "health_updated_at": health.get("updated_at"),
        "targets": targets_status,
    }


def _alert_dedupe_key(item: Dict[str, Any]) -> Tuple[str, str]:
    site = str(item.get("site") or "").strip().lower()
    if not site:
        url = str(item.get("url") or "")
        site = urlsplit(url).netloc.lower()
    handle = str(item.get("handle") or "").strip().lower()
    return (site, handle)


def _format_alert_item(item: Dict[str, Any]) -> str:
    title = str(item.get("title") or item.get("handle") or "Unknown item").strip()
    price = str(item.get("price") or "").strip()
    if price:
        return f"{title} ({price})"
    return title


def _truncate_text(text: str, limit: int = 220) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def build_mac_notification(
    diff_result: Dict[str, Any],
    error_threshold: int = 3,
    error_repeat_interval: int = 24,
) -> Optional[Dict[str, str]]:
    """Build a single low-noise macOS notification payload from batch_diff output."""
    alerts = diff_result.get("alerts") or {}
    raw_restocks = alerts.get("restocks") or []
    raw_new_in_stock = alerts.get("new_in_stock") or []

    seen_keys = set()
    restocks: List[Dict[str, Any]] = []
    for item in raw_restocks:
        if not isinstance(item, dict):
            continue
        key = _alert_dedupe_key(item)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        restocks.append(item)

    new_in_stock: List[Dict[str, Any]] = []
    for item in raw_new_in_stock:
        if not isinstance(item, dict):
            continue
        key = _alert_dedupe_key(item)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        new_in_stock.append(item)

    persistent_errors: List[Dict[str, Any]] = []
    for err in diff_result.get("errors") or []:
        if not isinstance(err, dict):
            continue
        try:
            consecutive = int(err.get("consecutive_errors", 0))
        except (TypeError, ValueError):
            continue
        if consecutive == error_threshold or (
            consecutive > error_threshold
            and error_repeat_interval > 0
            and (consecutive - error_threshold) % error_repeat_interval == 0
        ):
            persistent_errors.append(err)

    if not restocks and not new_in_stock and not persistent_errors:
        return None

    has_stock = bool(restocks or new_in_stock)
    title = "TCG Stock Alert" if has_stock else "TCG Monitor Error"

    if has_stock:
        subtitle_parts: List[str] = []
        if restocks:
            label = "Restock" if len(restocks) == 1 else "Restocks"
            subtitle_parts.append(f"{len(restocks)} {label}")
        if new_in_stock:
            subtitle_parts.append(f"{len(new_in_stock)} New In-Stock")
        subtitle = ", ".join(subtitle_parts)

        combined = restocks + new_in_stock
        shown = [_format_alert_item(item) for item in combined[:3]]
        message = "; ".join(shown)
        remaining = len(combined) - len(shown)
        if remaining > 0:
            message += f" (+{remaining} more)"
        if persistent_errors:
            err_label = "target" if len(persistent_errors) == 1 else "targets"
            message += f"; {len(persistent_errors)} {err_label} failing"
    else:
        err_label = "target" if len(persistent_errors) == 1 else "targets"
        if len(persistent_errors) == 1:
            count = int(persistent_errors[0].get("consecutive_errors", 0))
            subtitle = f"1 {err_label} failing ({count}x)"
        else:
            subtitle = f"{len(persistent_errors)} {err_label} failing"
        err_parts = [
            f"{err.get('target_name') or err.get('target_id') or 'Unknown'} ({err.get('consecutive_errors')}x)"
            for err in persistent_errors
        ]
        message = "; ".join(err_parts)

    return {
        "title": title,
        "subtitle": subtitle,
        "message": _truncate_text(message, 220),
        "sound": "Glass",
    }


def send_mac_notification(
    title: str,
    subtitle: str,
    message: str,
    sound: str = "Glass",
) -> Dict[str, Any]:
    """Send a native macOS notification via osascript without shell/script interpolation."""
    cmd = [
        "/usr/bin/osascript",
        "-e",
        "on run argv",
        "-e",
        "display notification (item 1 of argv) with title (item 2 of argv) subtitle (item 3 of argv) sound name (item 4 of argv)",
        "-e",
        "end run",
        "--",
        message,
        title,
        subtitle,
        sound,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"sent": False, "error": str(exc)}

    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or f"osascript exited with {proc.returncode}").strip()
        return {"sent": False, "error": err_text}

    return {
        "sent": True,
        "title": title,
        "subtitle": subtitle,
        "message": message,
    }


def _read_input_json(input_arg: str) -> Any:
    if input_arg == "-":
        return json.load(sys.stdin)
    with Path(input_arg).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local TCG stock & restock monitor")
    subparsers = parser.add_subparsers(dest="command", required=True)

    diff_parser = subparsers.add_parser("batch-diff", help="Diff scraped items against baselines")
    diff_parser.add_argument("--config", required=True, help="Path to targets.json")
    diff_parser.add_argument("--input", required=True, help="Path to scrape JSON file or '-' for stdin")
    diff_parser.add_argument(
        "--allow-init",
        action="store_true",
        help="Allow creating missing baseline files from this scrape",
    )
    diff_parser.add_argument(
        "--notify-mac",
        action="store_true",
        help="Send a consolidated macOS notification for actionable alerts",
    )

    status_parser = subparsers.add_parser("status", help="Show baseline and health status")
    status_parser.add_argument("--config", required=True, help="Path to targets.json")

    subparsers.add_parser("test-notify", help="Send a test macOS notification")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "test-notify":
        notify_result = send_mac_notification(
            title="TCG Stock Alert",
            subtitle="Test Notification",
            message="macOS alerts are active for TCG Stock & Restock Monitor.",
        )
        json.dump(notify_result, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0 if notify_result.get("sent") else 1

    config_path = Path(args.config)

    if args.command == "batch-diff":
        input_data = _read_input_json(args.input)
        result = batch_diff(config_path, input_data, allow_init=args.allow_init)
        if args.notify_mac:
            payload = build_mac_notification(result)
            if payload is None:
                result["notification"] = {"sent": False, "reason": "no_actionable_alerts"}
            else:
                result["notification"] = send_mac_notification(
                    title=payload["title"],
                    subtitle=payload["subtitle"],
                    message=payload["message"],
                    sound=payload["sound"],
                )
        json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0

    if args.command == "status":
        result = get_status(config_path)
        json.dump(result, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
