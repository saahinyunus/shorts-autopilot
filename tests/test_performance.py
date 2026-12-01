"""Topic planning steered by the channel's own view counts (engine/performance.py)."""
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import daily, performance
from engine.channels import load_channel
from engine.config import Settings
from engine.history import History, HistoryEntry
from engine.performance import VideoStat, collect, feedback_block

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


class FakeYouTube:
    def __init__(self, items, fail=None):
        self.items, self.fail, self.calls = items, fail, 0  # {video id: (views, likes, privacy)}

    def videos(self):
        def lst(part, id):
            self.calls += 1
            if self.fail:
                raise self.fail
            out = [
                {"id": v, "statistics": {"viewCount": str(self.items[v][0]), "likeCount": str(self.items[v][1])},
                 "status": {"privacyStatus": self.items[v][2]}}
                for v in id.split(",") if v in self.items
            ]
            return types.SimpleNamespace(execute=lambda: {"items": out})

        return types.SimpleNamespace(list=lst)


def entry(n, day, fmt="true_story", channel="money"):
    return HistoryEntry(plan_id=f"{channel}-{n}", channel=channel, topic=f"topic {n}", title=f"Title {n}",
                        video_id=f"v{n}", publish_at=f"2026-11-{day:02d}T13:00:00Z", format=fmt)


def test_only_public_videos_old_enough_count():
    entries = [entry(1, 20), entry(2, 30), entry(3, 21), entry(4, 22)]  # v2 is 2.5 days old
    yt = FakeYouTube({"v1": (50, 1, "public"), "v2": (900, 9, "public"), "v3": (70, 0, "private"), "v4": (5, 0, "public")})
    stats = collect(yt, entries, now=NOW)
    assert [(s.title, s.views) for s in stats] == [("Title 1", 50), ("Title 4", 5)]


def test_many_videos_are_read_in_batches_of_fifty():
    entries = [entry(n, 1 + n % 25) for n in range(120)]
    yt = FakeYouTube({f"v{n}": (n, 0, "public") for n in range(120)})
    assert len(collect(yt, entries, now=NOW)) == 120 and yt.calls == 3


def stats(n=12):
    fmts = ["true_story", "common_mistake", "study_or_experiment"]
    return [VideoStat(f"Video {i}", fmts[i % 3], views=10 * i, likes=0, age_days=5) for i in range(n)]


def test_the_block_shows_best_and_weakest_and_format_medians():
    block = feedback_block(stats(), allowed_formats=["true_story", "common_mistake"])
    best, weakest = block.split("Most viewed:")[1].split("Least viewed:")
    assert "110 views: Video 11" in best and "0 views: Video 0" in weakest and "Video 11" not in weakest
    assert "true_story" in block and "common_mistake" in block
    assert "study_or_experiment" not in block  # a format the channel no longer uses is not advertised
    assert "NEW subject" in block and "explore" in block


def test_too_little_data_gives_no_block():
    assert feedback_block(stats(performance.MIN_VIDEOS - 1)) == ""


def test_any_failure_gives_an_empty_block():
    history = History(entries=[entry(n, 1 + n) for n in range(12)])
    yt = FakeYouTube({}, fail=RuntimeError("quota"))
    assert performance.channel_feedback(Settings(_env_file=None), "money", history, youtube=yt) == ""


def test_the_planner_gets_the_block_only_for_channels_that_ask_for_it(tmp_path, monkeypatch):
    seen, asked = [], []

    def complete_json(system, user, schema):
        seen.append(user)
        topics = [
            ("Why Dutch tulip bulbs once cost as much as a canal house", "tulip mania"),
            ("How railway shares built and broke Victorian fortunes", "railway mania"),
            ("The salt tax that paid for an empire", "salt tax"),
            ("What the Silk Road charged merchants at every border", "Silk Road tolls"),
            ("How pepper became worth its weight in silver", "pepper trade"),
            ("Why the telegraph made New York and London one market", "transatlantic telegraph"),
            ("Erie Canal: the ditch that made grain cheap", "Erie Canal"),
            ("How cotton futures were invented in Liverpool", "cotton futures"),
        ]
        base = 4 * (len(seen) - 1)
        return {"topics": [{"topic": t, "subject": s, "format": "true_story"} for t, s in topics[base:base + 4]]}

    llm = types.SimpleNamespace(complete_json=complete_json)
    money = load_channel("money").model_copy(update={"performance_feedback": True})
    monkeypatch.setattr(daily, "load_channel", lambda cid: money if cid == "money" else load_channel(cid))
    settings = Settings(_env_file=None, state_dir=tmp_path / "state")
    lookup = lambda cid: asked.append(cid) or "\n\nAUDIENCE DATA: test block"  # noqa: E731
    _, errors = daily.build_plan(["money", "psychology"], NOW, settings, History(), lambda: llm, performance_lookup=lookup)
    assert asked == ["money"] and errors == []
    assert "AUDIENCE DATA: test block" in seen[0] and "AUDIENCE DATA" not in seen[1]


def test_both_real_channels_use_audience_data():
    for channel in ("money", "psychology"):
        real = json.loads((Path(__file__).resolve().parent.parent / "channels" / f"{channel}.json").read_text(encoding="utf-8"))
        assert real["performance_feedback"] is True, channel


class FakeAnalytics:
    def __init__(self, rows, fail=None):
        self.rows, self.fail, self.queries = rows, fail, []

    def reports(self):
        def query(**kw):
            self.queries.append(kw)
            if self.fail:
                raise self.fail
            start = kw["startIndex"] - 1
            page = self.rows[start : start + kw["maxResults"]]
            headers = [{"name": n} for n in ("video", "views", "averageViewDuration", "averageViewPercentage")]
            return types.SimpleNamespace(execute=lambda: {"columnHeaders": headers, "rows": page})

        return types.SimpleNamespace(query=query)


def test_watch_time_is_added_when_analytics_is_available():
    entries = [entry(n, 1 + n) for n in range(12)]
    yt = FakeYouTube({f"v{n}": (30 + n, 0, "public") for n in range(12)})
    analytics = FakeAnalytics([[f"v{n}", 30 + n, 10 + n, 20.0 + 5 * n] for n in range(12)])
    stats = collect(yt, entries, now=NOW, analytics=analytics)
    assert stats[0].watched_pct == 20.0 and stats[0].watched_sec == 10.0
    assert analytics.queries[0]["startDate"] == "2026-11-01" and analytics.queries[0]["ids"] == "channel==MINE"
    block = feedback_block(stats)
    furthest, soonest = block.split("Watched furthest")[1].split("Swiped away soonest:")
    assert "75% watched" in furthest and "Title 11" in furthest
    assert "20% watched" in soonest.split("Median per format")[0] and "Title 0" in soonest
    assert "% watched" in block.split("Median per format:")[1] and "watched to the end" in block


def test_more_than_two_hundred_videos_are_paged():
    rows = [[f"v{n}", 1, 1, 1.0] for n in range(450)]
    from engine.performance import watch_data

    analytics = FakeAnalytics(rows)
    assert len(watch_data(analytics, "2026-11-01", "2026-12-01")) == 450 and len(analytics.queries) == 3


def test_an_analytics_failure_keeps_the_view_counts():
    entries = [entry(n, 1 + n) for n in range(12)]
    yt = FakeYouTube({f"v{n}": (30 + n, 0, "public") for n in range(12)})
    stats = collect(yt, entries, now=NOW, analytics=FakeAnalytics([], fail=RuntimeError("forbidden")))
    assert len(stats) == 12 and all(s.watched_pct is None for s in stats)
    block = feedback_block(stats)
    assert block and "Watched furthest" not in block and "watched to the end" not in block


def test_watch_lists_ignore_videos_with_too_few_views():
    stats = [VideoStat(f"V{i}", "true_story", views=100 + i, likes=0, age_days=5, watched_pct=40.0, watched_sec=12) for i in range(10)]
    stats.append(VideoStat("Tiny", "true_story", views=3, likes=0, age_days=5, watched_pct=125.0, watched_sec=40))
    furthest = feedback_block(stats).split("Watched furthest")[1].split("Swiped away soonest:")[0]
    assert "Tiny" not in furthest


# ------------------------------------------------------------------ openings for the script writer
class FakeRetention:
    """Analytics fake answering the per-video retention-curve query."""

    def __init__(self, curves):
        self.curves, self.queries = curves, []  # {video id: [(elapsed ratio, relative performance)]}

    def reports(self):
        def query(**kw):
            self.queries.append(kw)
            vid = kw["filters"].split("==")[1]
            rows = [[r, p] for r, p in self.curves.get(vid, [])]
            return types.SimpleNamespace(execute=lambda: {"rows": rows})

        return types.SimpleNamespace(query=query)


def test_the_opening_score_averages_the_first_tenth_of_the_curve():
    from engine.performance import opening_score

    analytics = FakeRetention({"v1": [(0.01, 0.5), (0.05, 0.3), (0.10, 0.1), (0.5, 0.9)]})
    assert opening_score(analytics, "v1", "2026-11-01", "2026-12-01") == 30
    assert opening_score(analytics, "nothing", "2026-11-01", "2026-12-01") is None
    assert analytics.queries[0]["metrics"] == "relativeRetentionPerformance"


def hooked(n, day):
    e = entry(n, day)
    e.hook = f"Opening line number {n}?"
    return e


def test_the_script_writer_gets_the_openings_that_held_and_lost_viewers():
    from engine.performance import hook_feedback

    entries = [hooked(n, 1 + n) for n in range(8)] + [entry(99, 2)]  # the last one has no recorded hook
    yt = FakeYouTube({**{f"v{n}": (40, 0, "public") for n in range(8)}, "v99": (500, 0, "public")})
    analytics = FakeRetention({f"v{n}": [(0.05, n / 10)] for n in range(8)})
    block = hook_feedback(Settings(_env_file=None), "money", History(entries=entries), youtube=yt, analytics=analytics, now=NOW)
    held, lost = block.split("Held viewers best:")[1].split("Lost viewers fastest:")
    assert '70: "Opening line number 7?"' in held and '0: "Opening line number 0?"' in lost
    assert "Never copy one" in block
    assert len(analytics.queries) == 8  # nothing asked for the video without a hook


def test_no_openings_block_with_too_few_examples_or_too_few_views():
    from engine.performance import hook_feedback

    entries = [hooked(n, 1 + n) for n in range(8)]
    few_views = FakeYouTube({f"v{n}": (5, 0, "public") for n in range(8)})
    analytics = FakeRetention({f"v{n}": [(0.05, 0.5)] for n in range(8)})
    assert hook_feedback(Settings(_env_file=None), "money", History(entries=entries), youtube=few_views, analytics=analytics, now=NOW) == ""
    some = FakeYouTube({f"v{n}": (40, 0, "public") for n in range(3)})
    assert hook_feedback(Settings(_env_file=None), "money", History(entries=entries), youtube=some, analytics=analytics, now=NOW) == ""


def test_the_first_sentence_is_recorded_in_the_history():
    assert "hook" in HistoryEntry.model_fields
    source = (Path(__file__).resolve().parent.parent / "engine" / "pipeline.py").read_text(encoding="utf-8")
    assert '"hook": script.scenes[0].text' in source and "hook_feedback(" in source
