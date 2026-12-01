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
    best, weakest = block.split("Best performers:")[1].split("Weakest:")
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
