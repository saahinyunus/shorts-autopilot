"""View-based feedback for the topic planner: which of the channel's videos found an audience and which did not.

Views and likes come from the YouTube Data API. When the login also allows yt-analytics.readonly, the YouTube
Analytics API adds how much of each video people watched (average share and seconds), the signal Shorts are
ranked by; without it the feedback simply uses views. A video counts once it has been public
for MIN_AGE_DAYS, because Shorts collect most of their views in the first days. The planner gets the best and the
weakest videos plus medians per narrative format, and is told to exploit what works with NEW subjects
(about half of the topics) and to keep exploring the rest. Any failure gives an empty block: planning never
depends on it."""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timezone

MIN_AGE_DAYS = 3.0
MIN_VIDEOS = 10  # below this the numbers are noise
SHOW = 6  # best / weakest videos shown to the planner
SHOW_WATCH = 4  # videos shown per watch-time list
MIN_VIEWS_FOR_WATCH = 20  # a share watched over a handful of views says nothing


@dataclass
class VideoStat:
    title: str
    format: str
    views: int
    likes: int
    age_days: float
    watched_pct: float | None = None  # average share of the video watched (YouTube Analytics), None if unknown
    watched_sec: float | None = None  # average view duration in seconds
    video_id: str = ""


def watch_data(analytics, start_date: str, end_date: str) -> dict[str, tuple[float, float]]:
    """{video id: (average % watched, average seconds watched)} for the channel, from the Analytics API."""
    found: dict[str, tuple[float, float]] = {}
    start_index = 1
    while True:
        report = analytics.reports().query(
            ids="channel==MINE",
            startDate=start_date,
            endDate=end_date,
            dimensions="video",
            metrics="views,averageViewDuration,averageViewPercentage",
            sort="-views",
            maxResults=200,
            startIndex=start_index,
        ).execute()
        names = [h["name"] for h in report.get("columnHeaders", [])]
        rows = report.get("rows") or []
        for row in rows:
            r = dict(zip(names, row))
            found[r["video"]] = (float(r["averageViewPercentage"]), float(r["averageViewDuration"]))
        if len(rows) < 200:
            return found
        start_index += 200


def collect(
    youtube, entries, now: datetime | None = None, min_age_days: float = MIN_AGE_DAYS, analytics=None
) -> list[VideoStat]:
    """Statistics of the channel's public videos that are at least `min_age_days` old (history entries).
    With an Analytics client the share watched is added; if that call fails the views are still returned."""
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
    watched: dict[str, tuple[float, float]] = {}
    if analytics is not None and aged:
        first = min(e.publish_at for e, _ in aged)[:10]
        try:
            watched = watch_data(analytics, first, now.strftime("%Y-%m-%d"))
        except Exception as exc:  # noqa: BLE001 - views alone are still useful
            print(f"[plan] no watch-time data ({type(exc).__name__}: {str(exc)[:120]})")
    stats = []
    for e, age in aged:
        item = found.get(e.video_id)
        if not item or item.get("status", {}).get("privacyStatus") != "public":
            continue  # hidden or deleted videos (e.g. taken down for a wrong claim) teach nothing
        s = item.get("statistics", {})
        pct, sec = watched.get(e.video_id, (None, None))
        stats.append(
            VideoStat(
                e.title or e.topic, e.format, int(s.get("viewCount", 0)), int(s.get("likeCount", 0)), age, pct, sec,
                e.video_id,
            )
        )
    return stats


def _line(s: VideoStat) -> str:
    held = f", {s.watched_pct:.0f}% watched" if s.watched_pct is not None else ""
    return f"- {s.views} views{held}: {s.title}"


def _watch_line(s: VideoStat) -> str:
    return f"- {s.watched_pct:.0f}% watched ({s.watched_sec:.0f} s, {s.views} views): {s.title}"


def feedback_block(stats: list[VideoStat], allowed_formats: list[str] | None = None) -> str:
    """Prompt text for the planner, or "" when there is not enough data. Formats the channel may no longer use
    are left out of the per-format medians."""
    if len(stats) < MIN_VIDEOS:
        return ""
    ranked = sorted(stats, key=lambda s: (-s.views, -s.likes))
    median = statistics.median(s.views for s in stats)
    best = ranked[:SHOW]
    weakest = [s for s in ranked[-SHOW:] if s not in best]
    with_watch = [s for s in stats if s.watched_pct is not None]
    has_watch = len(with_watch) >= MIN_VIDEOS

    by_format: dict[str, list[VideoStat]] = {}
    for s in stats:
        if s.format and (not allowed_formats or s.format in allowed_formats):
            by_format.setdefault(s.format, []).append(s)

    def summary(name: str, group: list[VideoStat]) -> str:
        text = f"{name} {statistics.median(x.views for x in group):.0f} views"
        held = [x.watched_pct for x in group if x.watched_pct is not None]
        if has_watch and held:
            text += f" / {statistics.median(held):.0f}% watched"
        return f"{text} ({len(group)} videos)"

    formats = ", ".join(
        summary(name, group)
        for name, group in sorted(by_format.items(), key=lambda kv: -statistics.median(x.views for x in kv[1]))
        if len(group) >= 2
    )
    lines = [
        f"\n\nAUDIENCE DATA (this channel's {len(stats)} public videos that are at least "
        f"{MIN_AGE_DAYS:.0f} days old; median {median:.0f} views):",
        "Most viewed:",
        *[_line(s) for s in best],
        "Least viewed:",
        *[_line(s) for s in weakest],
    ]
    if has_watch:  # Shorts reach more viewers when people watch them to the end
        enough = [s for s in with_watch if s.views >= MIN_VIEWS_FOR_WATCH] or with_watch
        held = sorted(enough, key=lambda s: -s.watched_pct)
        top = held[:SHOW_WATCH]
        lines += [
            f"Watched furthest (average share of the video watched, videos with at least {MIN_VIEWS_FOR_WATCH} views):",
            *[_watch_line(s) for s in top],
            "Swiped away soonest:",
            *[_watch_line(s) for s in held[-SHOW_WATCH:] if s not in top],
        ]
    if formats:
        lines.append(f"Median per format: {formats}.")
    advice = (
        "Use this data: make about HALF of the topics the same KIND as the best performers (the same sub-area, "
        "angle and kind of hook) but always about a NEW subject; use the other half to explore sub-areas the "
        "channel has not tried yet. Stay away from what the weakest videos have in common. Prefer the formats "
        "with the higher medians, but never at the cost of a true, well-documented topic."
    )
    if has_watch:
        advice += " The share watched matters most on Shorts: favour the kinds of topics people watched to the end."
    lines.append(advice)
    return "\n".join(lines)


# ----------------------------------------------------------------------- openings (for the script writer)
OPENING_SHARE = 0.10  # "the opening" = the first 10% of the video (~3-4 s of a Short)
MIN_OPENINGS = 6  # openings with a score needed before the script writer gets examples
MAX_OPENING_QUERIES = 30  # one Analytics query per video: the newest ones are enough
SHOW_OPENINGS = 4


def opening_score(analytics, video_id: str, start_date: str, end_date: str) -> float | None:
    """How well the first seconds held viewers compared with YouTube videos of the same length, 0-100
    (50 = typical), from the audience-retention curve; None when YouTube has no curve for the video."""
    report = analytics.reports().query(
        ids="channel==MINE",
        startDate=start_date,
        endDate=end_date,
        dimensions="elapsedVideoTimeRatio",
        metrics="relativeRetentionPerformance",
        filters=f"video=={video_id}",
    ).execute()
    early = [float(row[1]) for row in report.get("rows") or [] if float(row[0]) <= OPENING_SHARE]
    return round(100 * sum(early) / len(early)) if early else None


def openings_block(scored: list[tuple[int, str, str]]) -> str:
    """[(score, first sentence, title)] -> text for the script writer, or "" with too few examples."""
    if len(scored) < MIN_OPENINGS:
        return ""
    ranked = sorted(scored, key=lambda x: -x[0])
    best = ranked[:SHOW_OPENINGS]
    worst = [x for x in ranked[-SHOW_OPENINGS:] if x not in best]
    return "\n".join(
        [
            "OPENINGS ON THIS CHANNEL (the spoken first sentence, and how well the first seconds held viewers "
            "compared with YouTube videos of the same length; 50 = typical, higher = fewer viewers swiped away):",
            "Held viewers best:",
            *[f'- {s}: "{hook}"' for s, hook, _ in best],
            "Lost viewers fastest:",
            *[f'- {s}: "{hook}"' for s, hook, _ in worst],
            "Write this video's first sentence in the spirit of the openings that held best and unlike the ones "
            "that lost viewers. Never copy one: it must fit THIS topic and be true.",
        ]
    )


def hook_feedback(settings, channel_id: str, history, youtube=None, analytics=None, now: datetime | None = None) -> str:
    """Opening examples for the script writer; "" without the Analytics login, with too few examples or on any
    failure (it never costs a video)."""
    try:
        now = now or datetime.now(timezone.utc)
        if youtube is None or analytics is None:
            from googleapiclient.discovery import build

            from engine.uploader import get_credentials

            credentials = get_credentials(settings, channel_id)
            if not any(sc.endswith("yt-analytics.readonly") for sc in (credentials.scopes or [])):
                return ""
            youtube = youtube or build("youtube", "v3", credentials=credentials, cache_discovery=False)
            analytics = analytics or build("youtubeAnalytics", "v2", credentials=credentials, cache_discovery=False)
        entries = [e for e in history.entries if e.channel == channel_id and e.hook]
        stats = collect(youtube, entries, now=now)
        by_id = {e.video_id: e for e in entries}
        candidates = [s for s in stats if s.views >= MIN_VIEWS_FOR_WATCH][-MAX_OPENING_QUERIES:]
        scored = []
        for s in candidates:
            e = by_id[s.video_id]
            score = opening_score(analytics, e.video_id, e.publish_at[:10], now.strftime("%Y-%m-%d"))
            if score is not None:
                scored.append((score, e.hook, s.title))
        block = openings_block(scored)
        if block:
            print(f"[script] {channel_id}: opening examples given to the script writer:\n{block}")
        return block
    except Exception as exc:  # noqa: BLE001
        print(f"[script] {channel_id}: no opening data ({type(exc).__name__}: {str(exc)[:120]})")
        return ""


def channel_feedback(settings, channel_id: str, history, youtube=None, analytics=None) -> str:
    """The feedback block for one channel; "" on any failure (no login, quota, network)."""
    try:
        if youtube is None:
            from googleapiclient.discovery import build

            from engine.uploader import get_credentials

            credentials = get_credentials(settings, channel_id)
            youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)
            if analytics is None and any(sc.endswith("yt-analytics.readonly") for sc in (credentials.scopes or [])):
                analytics = build("youtubeAnalytics", "v2", credentials=credentials, cache_discovery=False)
        from engine.channels import load_channel

        entries = [e for e in history.entries if e.channel == channel_id]
        block = feedback_block(collect(youtube, entries, analytics=analytics), load_channel(channel_id).formats)
        if block:
            print(f"[plan] {channel_id}: audience data used for topic planning:{block}")
        return block
    except Exception as exc:  # noqa: BLE001 - feedback is a bonus, never a reason to miss a slot
        print(f"[plan] {channel_id}: no audience data ({type(exc).__name__}: {str(exc)[:120]})")
        return ""
