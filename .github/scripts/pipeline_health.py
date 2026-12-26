"""Inspect the public files consumed by editors. Never echo provider content."""
import json
import re
from datetime import datetime
from pathlib import Path
from email.utils import parsedate_to_datetime

MAX_AGE = 7200
INPUTS = {"quote-sources": "sources", "hot": "platforms", "x-trends": "lanes",
          "trends": "geos", "ph": "items", "prices": "openrouter_models", "oss": "repos"}
STATUS = re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/(?:\w+|i/web)/status/[1-9]\d*(?:[/?#]|$)", re.I)


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _load(root, name):
    try:
        return _dict(json.loads((root / (name + ".json")).read_text(encoding="utf-8")))
    except (OSError, ValueError, RecursionError):
        return {}


def _time(value):
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return date if date.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        try:
            date = parsedate_to_datetime(value) if isinstance(value, str) else None
            return date if date and date.tzinfo else None
        except (ValueError, TypeError, IndexError, OverflowError):
            return None


def _status(url):
    return isinstance(url, str) and bool(STATUS.match(url))


def report(data_dir, now_iso, builder_results):
    """Only a broken core feed blocks delivery. Error and warning codes are fixed."""
    root = Path(data_dir)
    now = _time(now_iso)

    def age(value):
        then = _time(value)
        return (now - then).total_seconds() if now and then else None

    def fresh(value, limit=MAX_AGE):
        seconds = age(value)
        return seconds is not None and 0 <= seconds <= limit

    warnings, errors, inputs, counts = [], [], {}, {}
    failed = {key for key, value in _dict(builder_results).items()
              if value is False or value in ("FAILED", "failed", "error")}
    if "build_editorial_feed" in failed:
        errors.append("feed_builder_failed")
        failed.remove("build_editorial_feed")
    if failed:
        warnings.append("optional_builder_failed")
    counts["optional_builder_failures"] = len(failed)
    feed = _load(root, "editorial-feed")
    feed_age = age(feed.get("generated_at"))
    if feed_age is None or feed_age < 0:
        errors.append("feed_invalid_time")
    elif feed_age > MAX_AGE:
        errors.append("feed_stale")
    events = [r for r in _list(feed.get("events"))
              if isinstance(r, dict) and isinstance(r.get("title"), str) and r["title"].strip()]
    if not events:
        errors.append("feed_empty")
    counts["events"] = len(events)
    for use in ("read_source", "find_original", "reference_only"):
        counts[use] = sum(e.get("use") == use for e in events)
    for path in ("traffic", "vertical", "original"):
        counts[path] = sum(path in _list(e.get("paths")) for e in events)
    evidence = [_dict(e.get("evidence")) for e in events]
    counts["x_status"] = sum(_status(e.get("url")) for e in evidence)
    counts["excerpts"] = sum(e.get("read_status") == "excerpt_only" for e in evidence)
    counts["with_media"] = sum(bool(_list(e.get("media"))) for e in evidence)
    counts["with_history"] = sum(bool(_list(e.get("history_refs"))) for e in events)
    counts["published_24h"] = sum(fresh(e.get("published_at"), 86400) for e in events)
    counts["current_observations"] = sum(
        current.get("valid") is True and fresh(current.get("at"))
        for e in events for current in [_dict(_dict(e.get("observation")).get("current"))])
    for key in ("x_status", "read_source", "vertical", "excerpts", "with_media", "published_24h"):
        if not counts[key]:
            warnings.append("no_media" if key == "with_media" else "no_" + key)

    for name, field in INPUTS.items():
        obj = _load(root, name)
        key = name.replace("-", "_")
        rows = obj.get(field)
        updated = obj.get("fetched_at")
        current = fresh(updated)
        ok = (obj.get("ok") is True and current and isinstance(rows, (list, dict))
              and bool(rows) and "build_" + key not in failed)
        inputs[name] = {"ok": ok, "age_seconds": age(updated)}
        if not current:
            warnings.append(key + "_stale_or_missing_time")
        elif not ok:
            warnings.append(key + "_unavailable")
        if name in ("hot", "x-trends"):
            lanes = [_dict(v) for v in _dict(rows).values()]
            good = sum(ok and lane.get("ok") is True and fresh(lane.get("updated_at", updated))
                       and bool(_list(lane.get("items"))) for lane in lanes)
            counts[key + "_total"] = len(lanes)
            counts[key + "_active"] = good
            if ok and good < len(lanes):
                warnings.append(key + "_partial")
            if not good:
                warnings.append(key + "_no_active_lanes")
        if name == "quote-sources":
            sources = [s for s in _list(rows) if isinstance(s, dict)
                       and s.get("group") != "media_caution"]
            active = [s for s in sources if ok and s.get("status") == "ok"
                      and fresh(s.get("last_success_at", updated)) and _list(s.get("items"))]
            counts["quote_nonmedia"] = len(sources)
            counts["quote_active"] = len(active)
            counts["quote_link_only"] = sum(s.get("status") == "link_only" for s in sources)
            counts["quote_x_status"] = sum(_status(_dict(item).get("url"))
                                           for s in active for item in s["items"])
            counts["quote_no_publication_7d"] = sum(
                not any(fresh(_dict(item).get("published"), 7 * 86400) for item in s["items"])
                for s in active)
            if not counts["quote_x_status"]:
                warnings.append("no_quote_x_status")
            if not active:
                warnings.append("quote_no_active_sources")
            elif counts["quote_no_publication_7d"] == len(active):
                warnings.append("quote_no_recent_publications")

    posts = _load(root, "post-index")
    counts["x_embed_checked"] = sum(e.get("verification") == "x_oembed_author_id_prefix" for e in evidence)
    if posts:
        if posts.get("retry_after"):
            warnings.append("x_link_checks_paused")
        if posts.get("partial") or not posts.get("ok") or not fresh(posts.get("checked_at")):
            warnings.append("post_index_partial")
        if not counts["x_embed_checked"]:
            warnings.append("no_checked_x_links")
        if counts["x_embed_checked"] and "no_quote_x_status" in warnings:
            warnings.remove("no_quote_x_status")
    currents = _load(root, "current-sources")
    if currents:
        states = _dict(currents.get("sources"))
        counts["current_sources_ok"] = sum(_dict(st).get("ok") is True for st in states.values())
        counts["current_source_items"] = len(_list(currents.get("items")))
        if not fresh(currents.get("checked_at")) or counts["current_sources_ok"] < len(states):
            warnings.append("current_sources_partial")
    counts["x_within_1h"] = sum(e.get("type") == "x_status" and bool(e.get("verification"))
                                and fresh(r.get("published_at"), 3600) for r, e in zip(events, evidence))
    if posts and posts.get("live"):
        summary = _dict(posts.get("stats"))
        if summary.get("supplement_failures"):
            warnings.append("x_supplements_partial")
        authors = _dict(posts.get("authors"))
        if authors.get("state") in ("partial","unavailable","backoff","failed"):
            warnings.append("x_author_feeds_partial")
        counts["x_author_feeds_ok"] = authors.get("success",0)
        counts["x_author_rss_verified"] = summary.get("author_rss_verified",0)
        if fresh(posts.get("checked_at")):
            counts["x_authors"] = len(_list(_dict(posts.get("coverage")).get("handles")))
            counts["x_roster_verified"] = _dict(posts.get("coverage")).get("roster_verified", 0)
            counts["x_within_15m"] = summary.get("within_15m", 0)
            counts["x_authors_within_1h"] = summary.get("authors_within_1h", 0)
        newest=summary.get("latest_live_candidate_at",_dict(posts["live"]).get("latest_at"))
        if _dict(posts["live"]).get("state") == "ok" and not fresh(newest,3600):
            warnings.append("x_no_recent_live_match")
        if _dict(posts["live"]).get("state") not in ("ok", "empty"):
            warnings.append("x_live_feed_unavailable")
        if not counts["x_within_1h"]:
            warnings.append("no_x_verified_within_1h")
    previous = _dict(_load(root, "pipeline-health").get("counts"))
    drops = {}
    for key in ("events", "read_source", "vertical", "x_status", "excerpts", "with_media",
                "quote_active", "hot_active", "x_trends_active", "current_observations"):
        old = previous.get(key)
        if type(old) is int and old >= 4 and counts[key] * 2 <= old:
            drops[key] = {"before": old, "after": counts[key]}
            warnings.append("drop_" + key)
    return {"schema_version": 1, "checked_at": now_iso if now else None,
            "status": "failed" if errors else "degraded" if warnings else "ok",
            "warnings": warnings, "errors": errors, "feed_age_seconds": feed_age,
            "counts": counts, "inputs": inputs, "drops": drops}
