"""View-based feedback for the topic planner: which of the channel's videos found an audience and which did not.

Only the YouTube Data API is used (views / likes; no extra login scope). A video counts once it has been public
for MIN_AGE_DAYS, because Shorts collect most of their views in the first days. The planner gets the best and the
weakest videos plus the median views per narrative format, and is told to exploit what works with NEW subjects
(about half of the topics) and to keep exploring the rest. Any failure gives an empty block: planning never
depends on it."""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timezone

MIN_AGE_DAYS = 3.0
MIN_VIDEOS = 10  # below this the numbers are noise
SHOW = 6  # best / weakest videos shown to the planner


@dataclass
class VideoStat:
    title: str
    format: str
    views: int
    likes: int
    age_days: float


def collect(youtube, entries, now: datetime | None = None, min_age_days: float = MIN_AGE_DAYS) -> list[VideoStat]:
    """Statistics of the channel's public videos that are at least `min_age_days` old (history entries)."""
    now = now or datetime.now(timezone.utc)
    aged = []
    for e in entries:
        if not e.video_id or not e.publish_at:
            continue
        age = (now - datetime.fromisoformat(e.publish_at.replace("Z", "+00:00"))).total_seconds() / 86400
        if age >= min_age_days:
            aged.append((e, age))
    found: dict[str, dict] = {}
    for i in range(0, len(aged), 50):
        ids = ",".join(e.video_id for e, _ in aged[i : i + 50])
        for item in youtube.videos().list(part="statistics,status", id=ids).execute().get("items", []):
            found[item["id"]] = item
    stats = []
    for e, age in aged:
        item = found.get(e.video_id)
        if not item or item.get("status", {}).get("privacyStatus") != "public":
            continue  # hidden or deleted videos (e.g. taken down for a wrong claim) teach nothing
        s = item.get("statistics", {})
        stats.append(VideoStat(e.title or e.topic, e.format, int(s.get("viewCount", 0)), int(s.get("likeCount", 0)), age))
    return stats


def feedback_block(stats: list[VideoStat], allowed_formats: list[str] | None = None) -> str:
    """Prompt text for the planner, or "" when there is not enough data. Formats the channel may no longer use
    are left out of the per-format medians."""
    if len(stats) < MIN_VIDEOS:
        return ""
    ranked = sorted(stats, key=lambda s: (-s.views, -s.likes))
    median = statistics.median(s.views for s in stats)
    best = ranked[:SHOW]
    weakest = [s for s in ranked[-SHOW:] if s not in best]
    by_format: dict[str, list[int]] = {}
    for s in stats:
        if s.format and (not allowed_formats or s.format in allowed_formats):
            by_format.setdefault(s.format, []).append(s.views)
    formats = ", ".join(
        f"{f} {statistics.median(v):.0f} ({len(v)} videos)"
        for f, v in sorted(by_format.items(), key=lambda kv: -statistics.median(kv[1]))
        if len(v) >= 2
    )
    lines = [
        f"\n\nAUDIENCE DATA (views of this channel's {len(stats)} public videos that are at least "
        f"{MIN_AGE_DAYS:.0f} days old; median {median:.0f}):",
        "Best performers:",
        *[f"- {s.views} views: {s.title}" for s in best],
        "Weakest:",
        *[f"- {s.views} views: {s.title}" for s in weakest],
    ]
    if formats:
        lines.append(f"Median views per format: {formats}.")
    lines.append(
        "Use this data: make about HALF of the topics the same KIND as the best performers (the same sub-area, "
        "angle and kind of hook) but always about a NEW subject; use the other half to explore sub-areas the "
        "channel has not tried yet. Stay away from what the weakest videos have in common. Prefer the formats "
        "with the higher medians, but never at the cost of a true, well-documented topic."
    )
    return "\n".join(lines)


def channel_feedback(settings, channel_id: str, history, youtube=None) -> str:
    """The feedback block for one channel; "" on any failure (no login, quota, network)."""
    try:
        if youtube is None:
            from googleapiclient.discovery import build

            from engine.uploader import get_credentials

            youtube = build("youtube", "v3", credentials=get_credentials(settings, channel_id), cache_discovery=False)
        from engine.channels import load_channel

        entries = [e for e in history.entries if e.channel == channel_id]
        block = feedback_block(collect(youtube, entries), load_channel(channel_id).formats)
        if block:
            print(f"[plan] {channel_id}: audience data used for topic planning:{block}")
        return block
    except Exception as exc:  # noqa: BLE001 - feedback is a bonus, never a reason to miss a slot
        print(f"[plan] {channel_id}: no audience data ({type(exc).__name__}: {str(exc)[:120]})")
        return ""
