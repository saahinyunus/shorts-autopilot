"""Audit of 2026-12-01: the same subjects came back under new wordings (foot-in-the-door 5x, Milgram 3x, gold
standard 4x), invented sources reached the descriptions, myth_vs_reality took a quarter of all videos and
GitHub's late or dropped scheduled runs nearly left a slot empty. These tests pin the fixes."""
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import generator, planner
from engine.channels import load_channel, upcoming_slots
from engine.config import Settings
from engine.planner import covers_subject, plan_topics_detailed, subject_terms
from engine.variety import choose_formats


def test_subject_terms_keep_what_the_video_is_about():
    assert subject_terms("foot-in-the-door technique") == {"foot", "door"}
    assert subject_terms("Milgram experiment") == {"milgr"}
    assert subject_terms("Panic of 1907") == {"1907"}
    assert subject_terms("payday loans") == {"payda", "loan"}
    assert subject_terms("inflation") == set()  # a whole field never blocks itself
    assert subject_terms("") == set()


def test_a_new_angle_on_an_old_subject_is_a_repeat():
    published = [
        "Foot-in-the-door trick: how tiny asks hijack your decisions",
        "Milgram obedience experiment: why authority feels unstoppable",
        "Britain's 1924 Gold Standard Gamble - Why It Crashed",
        "Payday loan hidden fees explained",
    ]
    for subject in ("foot in the door technique", "the Milgram experiment", "gold standard", "payday loans"):
        assert any(covers_subject(subject_terms(subject), p) for p in published), subject
    assert covers_subject(subject_terms("Bretton Woods collapse of 1971"), "Bretton Woods system and the gold standard")
    assert not covers_subject(subject_terms("credit card rewards"), "Credit-card minimum payments: the hidden cost")
    for subject in ("door-in-the-face technique", "Asch conformity experiment", "compound interest", "inflation"):
        assert not any(covers_subject(subject_terms(subject), p) for p in published), subject


def fake_llm(batches):
    calls = []

    def complete_json(system, user, schema):
        calls.append(user)
        return {"topics": batches[min(len(calls), len(batches)) - 1]}

    return types.SimpleNamespace(complete_json=complete_json), calls


def test_the_planner_rejects_an_old_subject_and_says_why():
    channel = load_channel("psychology")
    previous = ["Foot-in-the-door trick: how tiny asks hijack your decisions"]
    first = [
        {"topic": "The true story behind the tiny favour that leads to a big yes", "subject": "foot-in-the-door technique", "format": "true_story"},
        {"topic": "Why the Asch line study still makes people doubt their own eyes", "subject": "Asch conformity experiment", "format": "study_or_experiment"},
    ]
    second = first[1:] + [{"topic": "How the bystander effect changes who helps in an emergency", "subject": "bystander effect", "format": "true_story"}]
    llm, calls = fake_llm([first, second])
    chosen = plan_topics_detailed(channel, 2, previous, llm)
    assert [c.subject for c in chosen] == ["Asch conformity experiment", "bystander effect"]
    assert "already covered" in calls[1] and "foot-in-the-door" in calls[1]


def test_two_topics_of_one_batch_cannot_share_a_subject():
    channel = load_channel("psychology")
    batch = [
        {"topic": "What the Stanford prison experiment got wrong about guards", "subject": "Stanford prison experiment", "format": "true_story"},
        {"topic": "The Stanford prison study's guards were coached, tapes show", "subject": "Stanford prison experiment", "format": "myth_vs_reality"},
        {"topic": "Why we trust confident people more than accurate ones", "subject": "confidence heuristic", "format": "common_mistake"},
    ]
    llm, _ = fake_llm([batch])
    assert [c.subject for c in plan_topics_detailed(channel, 2, [], llm)] == ["Stanford prison experiment", "confidence heuristic"]


def test_the_planner_asks_for_a_subject():
    assert "subject" in planner.TOPICS_SCHEMA["properties"]["topics"]["items"]["required"]


def test_a_format_used_in_the_last_three_videos_is_not_reused():
    recent = ["true_story", "myth_vs_reality", "common_mistake"]
    assert choose_formats(["myth_vs_reality"], recent) != ["myth_vs_reality"]
    assert choose_formats(["myth_vs_reality"], ["myth_vs_reality", "true_story", "common_mistake", "before_after"]) == ["myth_vs_reality"]


def test_sources_must_be_famous_and_are_fact_checked():
    assert "encyclopedia" in generator.SYSTEM_PROMPT_BASE and "never write a paper title" in generator.SYSTEM_PROMPT_BASE.lower()
    assert "named sources" in generator.FACT_CHECK_SYSTEM and "paper title" in generator.FACT_CHECK_SYSTEM


def test_production_plans_two_days_ahead(monkeypatch):
    monkeypatch.delenv("PLAN_WINDOW_HOURS", raising=False)
    settings = Settings(_env_file=None)
    assert settings.plan_window_hours >= 48
    channel = load_channel("money")
    now = datetime(2026, 12, 1, 3, 23, tzinfo=timezone.utc)
    slots = upcoming_slots(channel, now, settings.plan_lead_hours, settings.plan_window_hours)
    # a run that is the last one for a whole day still leaves the next day's slots filled
    assert len({s.date() for s in slots}) >= 2 and len(slots) >= 2 * len(channel.slots) - 1


def test_a_channel_can_be_limited_to_some_formats():
    allowed = ["true_story", "before_after"]
    picks = choose_formats(["study_or_experiment", "", "myth_vs_reality", ""], [], allowed)
    assert set(picks) <= set(allowed)
    money = load_channel("money")  # the frozen test copy may predate the field: the real file is checked below
    import json

    real = json.loads((Path(__file__).resolve().parent.parent / "channels" / "money.json").read_text(encoding="utf-8"))
    assert "study_or_experiment" not in real["formats"]  # money: invented studies came from this format
    assert money.id == "money"
