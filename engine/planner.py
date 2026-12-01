"""Topic planner: asks the LLM for fresh, non-repeating video topics for a channel."""
from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from .channels import ChannelConfig
from .generator import LLMOutputError, LLMProvider
from .variety import FORMAT_IDS, FORMATS

TOPICS_SCHEMA = {
    "type": "object",
    "properties": {
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "A specific, searchable video topic (5-14 words)"},
                    "subject": {
                        "type": "string",
                        "description": "The ONE core concept, study, event or person the video is about, 1-4 words, as people name it (e.g. 'foot-in-the-door technique', 'Panic of 1907', 'Milgram experiment')",
                    },
                    "format": {
                        "type": "string",
                        "enum": list(FORMAT_IDS),
                        "description": "The narrative format that suits this topic best",
                    },
                },
                "required": ["topic", "subject", "format"],
            },
        }
    },
    "required": ["topics"],
}

PLANNER_SYSTEM = """You plan topics for faceless 30-45 second YouTube Shorts channels.
Each topic must be specific (one clear idea a viewer could search for), surprising, defensible with
well-established facts, and answerable in ~40 seconds. Spread the topics across different sub-areas of the
niche; no two topics may cover the same idea. Respect the channel's rules and exclusions.
A new angle on an old subject is NOT a new topic: if a published video already covered a concept, study, event
or person (for example the foot-in-the-door technique, the Milgram experiment or the gold standard), never
pick that subject again, whatever the format or wording. Pick a different subject instead.
Never put a year, date or number into a topic unless you are certain of it (Silver Thursday was 1980, not 1978):
a wrong year in the topic becomes a wrong year in the video. When unsure, leave the year out."""

_STOP = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "why", "how", "what", "is", "are", "you", "your", "do", "does", "that", "this", "it", "with"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP}


# Words that say WHAT KIND of video it is, not what it is about: "the Stroop effect" and "the Stroop test" are one subject.
_GENERIC = {
    "experiment", "experiments", "effect", "effects", "bias", "biases", "study", "studies", "myth", "myths", "test",
    "technique", "techniques", "theory", "principle", "crisis", "panic", "trick", "tricks", "rule", "law",
    "fallacy", "paradox", "syndrome", "history", "explained", "truth", "real", "reality", "signs", "sign", "mistake",
    "mistakes", "story", "true", "hidden", "secret", "science", "psychology", "money", "great", "famous",
    "collapse", "birth", "rise", "fall", "boom", "bust", "shock", "impact",
}
# One of these alone is a whole field, not a subject: on its own it never blocks a topic.
_BROAD = {
    "infla", "inter", "debt", "savin", "credi", "bank", "money", "stock", "memor", "confi", "trust", "habit", "brain",
    "emoti", "price", "wage", "tax", "taxe", "loan", "incom", "budge", "inves", "fear", "stres", "decis", "persu",
    "motiv", "learn", "sleep", "focus", "socia",
}


def _stem(word: str) -> str:
    """Crude stem: singular, first five letters ("loans" and "loan" -> "loan", "mirroring" -> "mirro")."""
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return word[:5]


def _stems(text: str) -> set[str]:
    return {_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP and (len(w) >= 3 or w.isdigit())}


def subject_terms(subject: str) -> set[str]:
    """The distinctive word stems of a subject ("foot-in-the-door technique" -> {"foot", "door"}).
    Empty when the subject is only a broad field word, which must not block a whole area of the niche."""
    terms = {
        _stem(w)
        for w in re.findall(r"[a-z0-9]+", subject.lower())
        if w not in _STOP and w not in _GENERIC and (len(w) >= 3 or w.isdigit())
    }
    return set() if len(terms) <= 1 and terms <= _BROAD else terms


def covers_subject(terms: set[str], text: str) -> bool:
    """True if an earlier topic or title mentions every distinctive word of the subject (all but one when the
    subject has three or more: "Bretton Woods collapse" is the Bretton Woods subject)."""
    if not terms:
        return False
    missing = terms - _stems(text)
    found_specific = terms - missing - _BROAD  # "credit card rewards" vs "credit card payments": only "card" is specific
    return not missing or (len(terms) >= 3 and len(missing) <= 1 and len(found_specific) >= 2)


def is_duplicate(a: str, b: str) -> bool:
    """Near-duplicate topics: similar wording or most of the meaningful words shared."""
    if SequenceMatcher(None, a.lower(), b.lower()).ratio() >= 0.75:
        return True
    wa, wb = _words(a), _words(b)
    return bool(wa and wb) and len(wa & wb) / min(len(wa), len(wb)) >= 0.7


@dataclass
class PlannedTopic:
    topic: str
    format: str = ""  # one of variety.FORMAT_IDS, or "" when the planner gave none
    subject: str = ""  # the core concept, checked against every earlier topic and title


def _format_block(recent_formats: list[str], allowed: list[str] | None = None) -> str:
    lines = [f"- {fid}: {f['description']}" for fid, f in FORMATS.items() if not allowed or fid in allowed]
    used = ", ".join(recent_formats[-6:]) or "(none yet)"
    return (
        "\n\nGive every topic the narrative `format` that suits it best. Available formats:\n"
        + "\n".join(lines)
        + f"\nRecently used on this channel (oldest first): {used}. Spread the formats: do not give two topics "
        "in this list the same format and avoid the most recent ones."
    )


def plan_topics(
    channel: ChannelConfig, count: int, previous: list[str], provider: LLMProvider, max_attempts: int = 3
) -> list[str]:
    """Return exactly `count` new topics, none repeating `previous` or each other."""
    return [p.topic for p in plan_topics_detailed(channel, count, previous, provider, max_attempts)]


def plan_topics_detailed(
    channel: ChannelConfig,
    count: int,
    previous: list[str],
    provider: LLMProvider,
    max_attempts: int = 4,
    recent_formats: list[str] | None = None,
    audience: str = "",
) -> list[PlannedTopic]:
    """Like plan_topics, but every topic comes with the narrative format the planner chose for it."""
    seed = "\n".join(f"- {t}" for t in channel.topic_ideas)
    feedback = ""
    for attempt in range(1, max_attempts + 1):
        user = (
            f"CHANNEL BRIEF:\n{channel.brief()}\n\n"
            f"Example topics in this niche (for style only, do not reuse):\n{seed or '- (none)'}\n\n"
            "Already published (do NOT repeat or rephrase any of these):\n"
            + ("\n".join(f"- {t}" for t in previous[-300:]) or "- (nothing yet)")
            + audience
            + f"\n\nSuggest {count + 4} NEW topics, each about a subject none of the above covered."
            + f"{_format_block(recent_formats or [], channel.formats)}{feedback}"
        )
        try:
            raw = provider.complete_json(PLANNER_SYSTEM, user, TOPICS_SCHEMA)
            candidates = [
                (str(t.get("topic", "")).strip(), str(t.get("format", "")).strip(), str(t.get("subject", "")).strip())
                for t in raw.get("topics", [])
                if isinstance(t, dict)
            ]
        except LLMOutputError as exc:
            feedback = f"\n\nYour last answer was unusable: {exc}"
            continue

        chosen: list[PlannedTopic] = []
        rejected: list[str] = []
        for topic, fmt, subject in candidates:
            taken = previous + [t for c in chosen for t in (c.topic, c.subject) if t]
            terms = subject_terms(subject)
            if not 12 <= len(topic) <= 140 or any(is_duplicate(topic, other) for other in taken):
                rejected.append(topic)
            elif any(covers_subject(terms, other) for other in taken):
                rejected.append(f"{topic} (its subject '{subject}' was already covered)")
            else:
                ok_format = fmt in FORMATS and (not channel.formats or fmt in channel.formats)
                chosen.append(PlannedTopic(topic, fmt if ok_format else "", subject))
        if len(chosen) >= count:
            return chosen[:count]
        feedback = (
            f"\n\nOnly {len(chosen)} of your last topics were new and valid. "
            "These were rejected as repeats or malformed: " + "; ".join(rejected[:8])
        )
    raise RuntimeError(f"The planner could not find {count} new topics for '{channel.id}' after {max_attempts} attempts.")
