"""Bounded, persistent capacity observations and explicit sizing advice.

Advice is a headroom calculation over observed demand, not an automatic setting
change or a promise that capped demand has been measured. Collection gaps and
missing sensors are explicit; historical maxima are retained for 24 hours.
"""
from __future__ import annotations

import json
import math
import time
from typing import Any

GIB = 1024**3
MIB = 1024**2
WINDOW = 24 * 3600
HEADROOM = .25
SOURCE_PROBLEMS = ("rotation_error", "source_error", "blocked_source")
SINGLE_PROBLEMS = ("settings_error", "nginx_reopen_failed", "spool_cleanup", "service_alert_error")
REASONS = {"writer_open", "writer_open_or_lease_unavailable", "lease_unsupported", "permission_denied",
           "filesystem_error", "source_changed", "source_changed_or_opening", "source_missing",
           "helper_failed", "not_a_transport_spool", "unknown"}


def safe_problems(problems: dict[str, Any]) -> dict[str, Any]:
    """Keep bounded diagnostic evidence, never paths, exception text or settings.

    Older collectors used absolute filenames as metadata keys. Filter when
    reading snapshots as well as before persisting new samples.
    """
    safe = {}
    for key, value in problems.items():
        if not isinstance(value, dict):
            continue
        kind = key.partition(":")[0]
        if kind in SOURCE_PROBLEMS:
            group = safe.setdefault(kind, {"count": 0, "failures": []})
            group["count"] += int(finite(value.get("count")) or 1) if key == kind else 1
            failures = value.get("failures", []) if key == kind else [value]
            for item in failures[:8]:
                if len(group["failures"]) >= 8 or not isinstance(item, dict):
                    break
                group["failures"].append({k: item[k] for k in ("time", "errno", "offset")
                                          if finite(item.get(k)) is not None})
        elif key == "spool_cleanup":
            cleanup = {k: value[k] for k in ("time", "attempted", "removed", "retained", "awaiting_stability",
                       "attempted_bytes", "removed_bytes", "retained_bytes") if finite(value.get(k)) is not None}
            if isinstance(value.get("nginx_reopen_requested"), bool):
                cleanup["nginx_reopen_requested"] = value["nginx_reopen_requested"]
            reasons = value.get("reason_counts")
            if not isinstance(reasons, dict) or not reasons:
                reasons = {r: None for r in value.get("reasons", []) if isinstance(r, str)}
            counts = {k: v if finite(v) is not None else None for k, v in reasons.items() if k in REASONS}
            if value.get("error"):
                counts.setdefault("helper_failed", None)
            failures = []
            for item in value.get("failures", [])[:8]:
                if not isinstance(item, dict):
                    continue
                reason = item.get("reason")
                entry = {"reason": reason if isinstance(reason, str) and reason in REASONS else "unknown"}
                if finite(item.get("errno")) is not None:
                    entry["errno"] = item["errno"]
                if item.get("operation") in ("open", "set_owner", "restore_owner", "lease", "verify", "unlink"):
                    entry["operation"] = item["operation"]
                failures.append(entry)
            safe[key] = {**cleanup, "reason_counts": counts, "reasons": sorted(counts), "failures": failures}
        elif key in SINGLE_PROBLEMS:
            safe[key] = {k: value[k] for k in ("time", "errno") if finite(value.get(k)) is not None}
            if key == "nginx_reopen_failed":
                safe[key]["spools_retained"] = True
    return safe


def diagnostic_problems(db) -> dict[str, Any]:
    """Summarize errors by class without loading every failed source into memory."""
    problems = {}
    for kind in SOURCE_PROBLEMS:
        pattern = kind + ":*"
        count = db.execute("SELECT count(*) FROM metadata WHERE key GLOB ?", (pattern,)).fetchone()[0]
        if count:
            rows = db.execute("SELECT value FROM metadata WHERE key GLOB ? ORDER BY key LIMIT 8", (pattern,))
            problems[kind] = {"count": count, "failures": [json.loads(row[0]) for row in rows]}
    for kind in SINGLE_PROBLEMS:
        row = db.execute("SELECT value FROM metadata WHERE key=?", (kind,)).fetchone()
        if row:
            problems[kind] = json.loads(row[0])
    return safe_problems(problems)


def reclamation_status(spool: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    """Explain retained committed transport independently of unread collection."""
    now = time.time() if now is None else now
    committed = finite(spool.get("consumed_rotated_bytes"))
    cleanup = safe_problems({"spool_cleanup": spool.get("problems", {}).get("spool_cleanup")}).get("spool_cleanup", {})
    reasons = cleanup.get("reason_counts", {})
    explanations = {
        "writer_open": "A producer still has a committed spool open; inspect nginx log reopening and idle runtime producers.",
        "writer_open_or_lease_unavailable": "A writer is open or the filesystem refused the safety lease.",
        "lease_unsupported": "The filesystem does not support the safety lease required for reclamation.",
        "permission_denied": "Lease or removal permission was denied; inspect service identity and mount ownership.",
        "filesystem_error": "The filesystem refused reclamation; inspect the recorded errno and collector journal.",
        "source_changed": "A source changed after collection; it is preserved for another ingestion pass.",
        "source_changed_or_opening": "A source changed or a writer reopened it during reclamation.",
        "helper_failed": "The reclamation helper failed. Inspect the collector journal.",
    }
    if committed is None:
        state, reason = "unknown", "Committed transport usage has not been measured."
    elif not committed:
        state, reason = "caught_up", "No ingested transport spools await cleanup."
    elif not finite(cleanup.get("time")) or cleanup["time"] > now:
        state, reason = "unknown", "No valid cleanup timestamp. Check the collector release, clock and journal."
    elif now - cleanup["time"] > 60:
        state, reason = "stale", "The last reclamation attempt is over 60 seconds old; inspect the collector journal."
    elif cleanup.get("retained") or "helper_failed" in reasons:
        state = "blocked"
        reason = " ".join(explanations.get(key, key.replace("_", " ")) for key in reasons)
        reason = reason or "The reclamation helper failed; inspect spool_cleanup and the collector journal."
    else:
        state, reason = "pending", "Ingested spools await a safe cleanup pass. A writer may still be open."
    return {"state": state, "reason": reason, "attempted_at": cleanup.get("time"),
            "removed_bytes": cleanup.get("removed_bytes"), "retained_bytes": cleanup.get("retained_bytes"),
            "reason_counts": reasons}


def cleanup_advice(cleanup: dict[str, Any]) -> dict[str, Any]:
    return {"status": "investigate_cleanup", "value": None,
            "reason": "Committed transport occupies the allowance but is already ingested. "
                      + cleanup["reason"] + " Inspect spool_cleanup before increasing the budget."}


def finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def fresh(timestamp: Any, now: float) -> bool:
    stamp = finite(timestamp)
    return bool(stamp and 0 <= now - stamp <= 60)


def transport_advice(problems: dict[str, Any]) -> dict[str, Any] | None:
    if "rotation_error" in problems or "nginx_reopen_failed" in problems:
        return {"status": "investigate_rotation", "value": None,
                "reason": "Check log rotation, available disk space and nginx reopening before changing the limit."}
    if "settings_error" in problems:
        return {"status": "investigate_settings", "value": None,
                "reason": "The collector kept its prior settings. Inspect the effective telemetry configuration."}
    return None


def incident_update(state: dict[str, Any], value: float, limit: float, *, now: float,
                    hold: float, cooldown: float, reminder: float) -> str | None:
    """Mutate one durable incident, returning only meaningful notifications.

    Cooldown bounds deterioration notifications; it is *not* a repeat interval.
    Recovery requires sustained usage below 80% of the triggering threshold.
    Old health_alerts records are accepted without resetting active incidents.
    """
    if finite(value) is None or finite(limit) in (None, 0):
        return None
    ratio = value / limit
    state.setdefault("active", False)
    state.setdefault("since", None)
    state.setdefault("last_sent", 0)
    state.setdefault("episodes", 0)
    state["value"], state["limit"], state["observed_at"] = value, limit, now
    state["high_water"] = max(value, state.get("high_water", 0))
    if ratio >= 1:
        if state["since"] is None or state["since"] > now:
            state["since"] = now
        state["clear_since"] = None
        if now - state["since"] < hold:
            return None
        event = None
        if not state["active"]:
            state["active"] = True
            state["episodes"] += 1
            event = "onset"
        elif now - state["last_sent"] >= cooldown and ratio >= max(1.25, state.get("sent_ratio", ratio) * 1.5):
            event = "worsened"
        elif now - state["last_sent"] >= max(reminder, cooldown):
            event = "reminder"
        if event:
            state["last_sent"], state["sent_ratio"] = now, ratio
            state["last_event"] = event
        return event
    if not state["active"]:
        state["since"] = None
        return None
    if ratio > .8:
        state["clear_since"] = None
        return None
    if state.get("clear_since") is None or state["clear_since"] > now:
        state["clear_since"] = now
    if now - state["clear_since"] < hold:
        return None
    state.update(active=False, since=None, clear_since=None, last_event="recovered")
    return "recovered"


class CapacityTracker:
    def __init__(self, store) -> None:
        self.store = store
        row = store.db.execute("SELECT value FROM metadata WHERE key='capacity_internal:history'").fetchone()
        try:
            self.history = json.loads(row[0]) if row else {}
        except (ValueError, TypeError):
            self.history = {}
        self.history.setdefault("hours", {})

    def observe(self, sample: dict[str, Any], spool: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        problems = safe_problems(spool.get("problems", {}))
        old = self.history.get("previous", {})
        elapsed = now - old.get("stamp", now)
        # Missing time is not reported as either healthy or saturated time.
        duration = elapsed if 0 < elapsed <= 60 else 0
        hours = self.history["hours"]
        hours = {key: value for key, value in hours.items() if now - WINDOW <= float(key) * 3600 <= now}
        self.history["hours"] = hours
        bucket = hours.setdefault(str(int(now // 3600)), {})
        memory = sample.get("memory", {})
        cpu = sample.get("cpu", {})
        pids = sample.get("pids", {})
        usage = spool.get("budgeted_spool_bytes", spool.get("spool_bytes"))
        definitions = [
            ("telemetry_spool", "Telemetry transport", "TELEMETRY_SPOOL_MAX_GIB", "GiB", usage, spool.get("spool_max_bytes"), GIB),
            ("telemetry_history", "Telemetry history", "TELEMETRY_MAX_GIB", "GiB", spool.get("history_active_bytes"), spool.get("history_max_bytes"), GIB),
            ("memory", "Memory", "GETBIBLE_MEMORY_LIMIT" if sample.get("scope") == "cgroup" else None, "GiB", memory.get("current_bytes"), memory.get("limit_bytes"), GIB),
            ("cpu", "CPU", "GETBIBLE_CPU_LIMIT" if sample.get("scope") == "cgroup" else None, "cores", cpu.get("used_units"), cpu.get("capacity"), 1),
            ("pids", "Processes / threads", "GETBIBLE_PIDS_LIMIT" if sample.get("scope") == "cgroup" else None, "tasks", pids.get("current"), pids.get("limit"), 1),
        ]
        for disk in sample.get("disks", []):
            definitions.append(("disk:" + disk["path"], "Filesystem " + disk["path"], None, "GiB",
                                disk.get("used_bytes"), disk.get("total_bytes"), GIB))
        current = []
        for key, label, setting, unit, value, limit, scale in definitions:
            value, limit = finite(value), finite(limit)
            if value is None or limit in (None, 0):
                current.append({"id": key, "label": label, "setting": setting, "unit": unit,
                                "available": False, "recommendation": {"status": "unavailable", "value": None,
                                "reason": "The effective limit or measured usage is unavailable."}})
                continue
            record = bucket.setdefault(key, {"peak": 0, "samples": 0, "seconds": 0,
                                             "saturated_seconds": 0, "saturated_samples": 0, "episodes": 0})
            above = value >= limit * .9
            record["peak"] = max(record["peak"], value)
            record["samples"] += 1
            record["seconds"] += duration
            if key == "telemetry_spool" and finite(spool.get("consumed_rotated_bytes")) is not None:
                # Committed transport occupying disk is reclamation pressure,
                # not evidence that producers need a larger transport allowance.
                record["sizing_peak"] = max(record.get("sizing_peak", 0),
                                             max(0, value - spool["consumed_rotated_bytes"]))
                record["sizing_samples"] = record.get("sizing_samples", 0) + 1
                record["sizing_seconds"] = record.get("sizing_seconds", 0) + duration
            if above:
                record["saturated_seconds"] += duration
                record["saturated_samples"] += 1
                if not old.get("above", {}).get(key, False):
                    record["episodes"] += 1
            aggregate = [hour[key] for hour in hours.values() if key in hour]
            row = {"id": key, "label": label, "setting": setting, "unit": unit, "available": True,
                   "effective_limit": limit / scale, "used": value / scale, "usage_fraction": value / limit,
                   "high_water": max(item["peak"] for item in aggregate) / scale,
                   "samples": sum(item["samples"] for item in aggregate),
                   "observed_seconds": sum(item["seconds"] for item in aggregate),
                   "saturated_seconds": sum(item["saturated_seconds"] for item in aggregate),
                   "saturated_samples": sum(item["saturated_samples"] for item in aggregate),
                   "episodes": sum(item["episodes"] for item in aggregate), "saturation_threshold": .9}
            if key == "telemetry_spool":
                sizing = [item for item in aggregate if "sizing_peak" in item]
                row.update(sizing_high_water=max((item["sizing_peak"] for item in sizing), default=0) / scale,
                           sizing_samples=sum(item["sizing_samples"] for item in sizing),
                           sizing_observed_seconds=sum(item["sizing_seconds"] for item in sizing))
            row["recommendation"] = self._recommend(row, sample, spool, now=now)
            current.append(row)
        rates = {"producer_bytes_per_second": None, "collector_bytes_per_second": None,
                 "backlog_growth_bytes_per_second": None, "collector_records_per_second": None}
        counters = ("committed_bytes", "committed_records", "unread_bytes", "compressed_pending_bytes")
        same_instance = bool(spool.get("collector_instance")) and old.get("instance") == spool.get("collector_instance")
        continuous = duration and same_instance and all(
            finite(snapshot.get(key)) is not None for snapshot in (spool, old) for key in counters)
        if continuous:
            committed = spool["committed_bytes"] - old["committed_bytes"]
            records = spool["committed_records"] - old["committed_records"]
            growth = spool["unread_bytes"] - old["unread_bytes"]
            if committed >= 0 and records >= 0:
                rates.update(collector_bytes_per_second=committed / duration,
                             collector_records_per_second=records / duration,
                             backlog_growth_bytes_per_second=growth / duration)
                if not spool.get("compressed_pending_bytes") and not old.get("compressed_pending_bytes"):
                    rates["producer_bytes_per_second"] = max(0, committed + growth) / duration
        backlog = [finite(spool.get(k)) for k in ("unread_files", "unread_bytes", "compressed_pending_bytes")]
        pending = any(backlog)
        since = old.get("backlog_since") if continuous and old.get("backlog_since") is not None else now
        since = since if pending else None
        observations = self.history.setdefault("rates", [])
        if not continuous:
            observations.clear()
        observations[:] = [row for row in observations if now - 300 <= row["stamp"] <= now]
        observations.append({"stamp": now, **rates})
        # Bounded at the default five-second sampling interval; faster custom
        # metrics never make diagnostic memory or stored state unbounded.
        del observations[:-120]
        for key in rates:
            values = [row[key] for row in observations if row.get(key) is not None]
            rates[key] = sum(values) / len(values) if values else None
        backlog_age = now - since if since is not None else 0
        collecting = rates["collector_bytes_per_second"]
        growth = rates["backlog_growth_bytes_per_second"]
        state = "unknown" if collecting is None or None in backlog else "caught_up" if not pending else (
            "stalled" if collecting == 0 and backlog_age >= 60 else "falling_behind" if growth and growth > 0 and backlog_age >= 60 else "catching_up")
        for row in current:
            if row["id"] == "telemetry_spool" and state in {"stalled", "falling_behind"}:
                row["recommendation"] = {"status": "investigate_collection", "value": None,
                    "reason": "The backlog is not clearing. A larger spool only delays exhaustion; inspect collection throughput and blocked sources first."}
            elif row["id"] == "telemetry_spool":
                row["recommendation"] = transport_advice(problems) or row["recommendation"]
        result = {"sampled_at": now, "window_seconds": WINDOW, "headroom_fraction": HEADROOM,
                  "limits": current, "collection": {"state": state, "backlog_observed_seconds": backlog_age,
                  "active_bytes": spool.get("active_bytes"), "active_files": spool.get("active_files"),
                  "rotated_spool_bytes": spool.get("rotated_spool_bytes"),
                  "pending_archive_bytes": spool.get("pending_archive_bytes"),
                  "unread_bytes": spool.get("unread_bytes"), "unread_files": spool.get("unread_files"),
                  "budgeted_spool_bytes": usage, "retained_archive_bytes": spool.get("retained_archive_bytes"),
                  "consumed_rotated_bytes": spool.get("consumed_rotated_bytes"),
                  "reclamation": reclamation_status(spool, now=now),
                  "compressed_pending_bytes": spool.get("compressed_pending_bytes"), "rate_window_seconds": 300,
                  "rate_samples": len(observations), **rates}, "problems": problems,
                  "note": "Suggested values use observed peak / 0.75. Capped demand is a lower bound, not an ideal-value guarantee. No setting is changed automatically."}
        self.history["previous"] = {"stamp": now, "instance": spool.get("collector_instance"),
            **{key: spool.get(key) for key in counters},
            "backlog_since": since, "above": {row["id"]: row.get("usage_fraction", 0) >= .9 for row in current}}
        self.store.set_metadata("capacity_internal:history", self.history)
        self.store.set_metadata("capacity", result)
        return result

    @staticmethod
    def _recommend(row: dict[str, Any], sample: dict[str, Any], spool: dict[str, Any],
                   *, now: float | None = None) -> dict[str, Any]:
        if row["id"] == "telemetry_spool":
            if (finite(spool.get("consumed_rotated_bytes")) or 0) > spool.get("spool_max_bytes", GIB) * .25:
                return cleanup_advice(reclamation_status(spool, now=now))
            seconds = row.get("sizing_observed_seconds", 0)
            samples = row.get("sizing_samples", 0)
        else:
            seconds, samples = row["observed_seconds"], row["samples"]
        if seconds < 60 or samples < 6:
            return {"status": "insufficient_data", "value": None,
                    "reason": "Collect at least 60 observed seconds and six samples before sizing."
                              + (" Transport sizing requires fresh measurements separating committed spools from demand."
                                 if row["id"] == "telemetry_spool" else "")}
        if row["setting"] is None:
            return {"status": "operator_review", "value": None,
                    "reason": "This is a host/filesystem measurement, not an adjustable application allowance. Review physical headroom and workload."}
        peak = row.get("sizing_high_water", row["high_water"])
        desired = max(row["effective_limit"], peak / (1 - HEADROOM))
        quantum = .1 if row["unit"] == "cores" else .25 if row["id"] == "memory" else 1
        desired = math.ceil(desired / quantum) * quantum
        if row["id"] in {"telemetry_spool", "telemetry_history"}:
            disks = sample.get("disks", [])
            if not disks:
                return {"status": "headroom_unknown", "value": None, "reason": "Filesystem free space is unavailable."}
            headroom = min(max(0, disk.get("free_bytes", 0) - max(GIB, disk.get("total_bytes", 0) * .1)) for disk in disks) / GIB
            if desired - row["effective_limit"] > headroom:
                return {"status": "insufficient_headroom", "value": None,
                        "reason": "The suggested increase does not fit measured filesystem headroom while retaining a 10% / 1 GiB reserve."}
        if row["id"] == "memory" and desired > row["effective_limit"]:
            available = finite(sample.get("memory", {}).get("host_available_bytes"))
            if available is None or (desired - row["effective_limit"]) * GIB > available * .5:
                return {"status": "headroom_unknown" if available is None else "insufficient_headroom", "value": None,
                        "reason": "An increased container memory limit needs confirmed host headroom; reserve at least half of currently available host memory."}
        return {"status": "adequate" if desired <= row["effective_limit"] else "suggested",
                "value": round(desired, 2), "reason": "Observed 24-hour peak with 25% headroom; never automatically lowers the current allowance."
                    + (" Already ingested rotated transport is excluded from sizing demand."
                       if row["id"] == "telemetry_spool" else ""),
                "assumptions": "Observed demand may be censored by current limits. Confirm workload and physical/provider capacity before applying."}


def capacity_report(store, *, now: float | None = None) -> dict[str, Any]:
    """Read a tiny persisted diagnostic snapshot, never scan traffic history."""
    now = time.time() if now is None else now
    row = store.db.execute("SELECT value FROM metadata WHERE key='capacity'").fetchone()
    if not row:
        return {"state": "insufficient_data", "limits": [], "collection": {"state": "unknown"},
                "note": "Capacity observations will appear after the collector samples this release."}
    result = json.loads(row[0])
    incidents = store.db.execute("SELECT value FROM metadata WHERE key='health_alerts'").fetchone()
    incident_state = json.loads(incidents[0]) if incidents else {}
    result["incidents"] = [{"id": key, **value} for key, value in incident_state.items()
                           if isinstance(value, dict) and value.get("active")]
    stamp = finite(result.get("sampled_at"))
    result["age_seconds"] = now - stamp if stamp and stamp <= now else None
    result["stale"] = not fresh(stamp, now)
    result["state"] = "stale" if result["stale"] else "observed"
    result["problems"] = safe_problems(result.get("problems", {}))
    collection = result.setdefault("collection", {})
    # A cleanup sample can expire between capacity snapshots.
    if not result["stale"]:
        collection["reclamation"] = reclamation_status(
            {**collection, "problems": result.get("problems", {})}, now=now)
        for row in result.get("limits", []):
            if row.get("recommendation", {}).get("status") == "investigate_cleanup":
                row["recommendation"] = cleanup_advice(collection["reclamation"])
    if result["stale"]:
        collection["state"] = "stale"
        collection["reclamation"] = {"state": "stale",
                                     "reason": "Collection is not providing current reclamation observations."}
        for item in result.get("limits", []):
            item["recommendation"] = {"status": "stale", "value": None, "reason": "Collection is not providing current observations."}
    return result
