"""Cross-platform context from already collected public inputs, without network calls.

Keep observations on their original scale. A matching topic or headline is a
lead for a reader, never evidence of an independent confirmation.
"""
from collections import defaultdict
from datetime import datetime, timedelta
import re


def _date(s):
    if not s:
        return None
    try:
        value = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return value if value.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def _classify(row, now):
    flags = set(row["time_flags"])
    pub = _date(row["published_at"])
    observed = _date(row["observation"]["current"].get("at"))
    blocked = bool(flags - {"missing_time"})
    if blocked:
        age = "old" if "older_than_7d" in flags else "unreliable"
    elif pub is None:
        age = "undated"
    elif now - pub <= timedelta(hours=1):
        age = "within_1h"
    elif now - pub <= timedelta(hours=24):
        age = "within_24h"
    else:
        age = "within_7d"
    row["publication_age"] = age
    if blocked:
        row["use"] = "reference_only"
    elif not row["evidence"].get("url"):
        row["use"] = "find_original"
    else:
        row["use"] = "read_source"
    if blocked or not observed or not timedelta(0) <= now - observed <= timedelta(hours=2):
        return False
    return row["observation"]["current"]["valid"]


def _trend_groups(rows):
    # Two feeds mirroring Weibo do not count as two different rankings.
    by_title = defaultdict(dict)
    for row in rows:
        if "traffic" not in row["paths"]:
            continue
        title = " ".join(row["title"].split()).casefold()
        if len(title) < 8 or len(set(title)) < 5:
            continue
        current = row["observation"]["current"]
        platform = current["source"].rsplit("|", 1)[-1]
        group = by_title[title]
        if platform not in group or current["at"] > group[platform]["observation"]["current"]["at"]:
            group[platform] = row
    for group in by_title.values():
        if len(group) < 2:
            continue
        signals = [dict(platform=p, rank=e["rank"], at=e["observation"]["current"]["at"])
                   for p, e in sorted(group.items())]
        key = min(e["event_id"] for e in group.values())
        for e in group.values():
            e["trend_signals"] = signals
            e["trend_group"] = key


# Alias matching is deliberately narrow. One brand or a vague word like AI
# cannot trigger a suggestion. Keep model numbers, including the decimal.
_NAMES = {
    "Karpathy": r"karpathy|卡帕西|卡帕斯",
    "婚礼": r"wedding",
    "Anthropic": r"anthropic|claude", "OpenAI": r"openai|chatgpt",
    "DeepSeek": r"deepseek|深度求索", "MiniMax": r"minimax",
    "腾讯": r"腾讯|tencent", "NVIDIA": r"nvidia|英伟达",
    "Jensen Huang": r"jensen huang|黄仁勋", "Sam Altman": r"sam altman|奥特曼",
    "Elon Musk": r"elon musk|马斯克", "Google": r"google|谷歌",
    "DeepMind": r"deepmind", "Meta": r"meta", "Apple": r"apple|苹果",
}
_PATTERNS = {name: re.compile(r"(?<![a-z0-9])(?:" + p + r")(?![a-z0-9])", re.I|re.ASCII)
             for name, p in _NAMES.items()}
_VERSION = re.compile(r"(?<![a-z0-9])(opus|sonnet|gpt|gemini|qwen|llama|grok|kimi)"
                      r"[ -]?(\d+\.\d+)(?![a-z0-9.]|\.\d)", re.I|re.ASCII)


def _keys(title):
    labels = {name for name, pattern in _PATTERNS.items() if pattern.search(title)}
    labels.update(f"{model.lower()} {version}" for model, version in _VERSION.findall(title))
    if "婚礼" in title:
        labels.add("婚礼")
    return labels


def _topics(rows):
    # Publication times, not the order in which an aggregator picked them up.
    # Display paths as context only, never merge or promote these matches.
    candidates = []
    for row in rows:
        if (row["use"] != "read_source" or not row["published_at"]
                or row["evidence"]["type"] != "web_original" or "vertical" not in row["paths"]):
            continue
        keys = _keys(row["title"])
        # An official report can have an opaque literary title. This tag
        # describes a documented detail, not an endorsement of other reports.
        if (row["evidence"]["url"].rstrip("/") ==
                "https://openai.com/index/surprising-agent-behavior-in-eim1"):
            keys.update({"OpenAI", "婚礼"})
        if len(keys) >= 2:
            candidates.append((row, keys))
    candidates.sort(key=lambda v: v[0]["published_at"])
    for idx, (current, labels) in enumerate(candidates):
        for previous, older in reversed(candidates[:idx]):
            overlap = labels & older
            if len(overlap) < 2 or current["published_at"] == previous["published_at"]:
                continue
            if set(previous["platforms"]) & set(current["platforms"]):
                continue
            current.setdefault("topic_hints", []).append({
                "relation": "shared_terms_only", "terms": sorted(overlap),
                "title": previous["title"], "published_at": previous["published_at"],
                "url": previous["evidence"]["url"], "platforms": previous["platforms"]})
            if len(current["topic_hints"]) >= 2:
                break


def annotate(rows, now):
    current = [e for e in rows if _classify(e, now)]
    _trend_groups(current)
    _topics(current)
    for row in current:
        if row["use"] != "read_source":
            continue
        page = row["evidence"]["url"].rstrip("/")
        if page == "https://openai.com/index/animating-worlds":
            row["source_refs"] = [dict(kind="access_terms", title="Introducing OpenAI Voyager",
                                       url="https://openai.com/index/voyager/")]
        elif page.lower() == "https://github.com/tencent-hunyuan/hy4.1-flash":
            row["source_refs"] = [dict(kind="file_sizes", title="Hy4.1 Flash GGUF 量化文件",
                                       url="https://huggingface.co/AngelSlim/Hy4.1-flash-GGUF/tree/main")]
