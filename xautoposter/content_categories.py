"""Editorial purpose labels, separate from the actual publication format.

These labels organize measured samples; they are never evidence of engagement,
personal experience or a test. Historic question/tool-share labels stay unknown
until somebody classifies their purpose explicitly.
"""

import json

from .publication import publication_for


CATEGORY_VERSION = 2
CONTENT_TYPES = ("ai_news", "hot_take", "tool_review", "life_discussion", "project_intro")
# Read-only history vocabulary. A former quote quota is never a project quota.
LEGACY_CONTENT_TYPES = ("ai_news", "hot_take", "tool_review", "life_discussion", "quote")
LEGACY_PROPOSAL_CONTENT_TYPES = ("ai_news", "hot_take", "tool_share", "question", "quote", "other")
LEGACY_SEMANTIC_TYPES = frozenset(LEGACY_CONTENT_TYPES) - {"quote"}
LEGACY_FORMAT_BASES = frozenset({"format_heuristic_v1_not_manual_category"})
CONTENT_LABELS = {
    "ai_news": "AI 资讯",
    "hot_take": "热点观点",
    "tool_review": "工具实践",
    "life_discussion": "生活讨论",
    "project_intro": "项目介绍",
}
BASE_PURPOSE_MIX = {"ai_news": 30, "hot_take": 20, "tool_review": 10,
                    "life_discussion": 10, "project_intro": 20}
FLEXIBLE_PERCENT = 10
# The initial flexible ten points go to two under-represented types. It is
# still ONE measured five-category strategy, never an extra quota or category.
INITIAL_FLEX_ALLOCATION = {"ai_news": 0, "hot_take": 0, "tool_review": 5,
                           "life_discussion": 5, "project_intro": 0}
BASELINE_MIX = {key: value + INITIAL_FLEX_ALLOCATION[key] for key, value in BASE_PURPOSE_MIX.items()}


CATEGORY_BRIEF = """
content_type is the dominant editorial PURPOSE, metadata only; do not print its label:
ai_news: concrete dated AI news and essential facts.
hot_take: one reasoned view of a supplied timely public discussion.
tool_review: a specific tool workflow, practical use or comparison supported by the supplied evidence.
Documentation can establish documented behavior, not firsthand results. Attribute others' tests;
never claim this account tried a tool without actual test records. Explain a useful limit or cost.
life_discussion: a grounded everyday choice, habit or cultural/life discussion. A question mark alone
does not make an AI or tool post a life discussion. Never invent personal experiences or reactions.
project_intro: explain one project through a concrete problem, surprising finding, barrier or grounded
comparison. Make its concrete use understandable; include documented benefits or material limitations
where they matter, without a mandatory problem-benefit-limit paragraph sequence. Prefer AI, open source
and creator tools; actual crypto products, robots, hardware and independent projects also fit.
Distinguish shipped abilities from roadmap promises; document risks and promotional relationships.
Native quote is a publication format, never an editorial purpose. Every purpose can use a verified
quote card. An article link alone is not a native quote, and format must not change the purpose.
The program verifies that format after composing. Never invent a missing type, imitate a breakout
post's formula, or weaken evidence, relevance, quality or safety checks to fill a mix.
"""


def _evidence(post):
    raw = post.get("evidence_json", {})
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def valid_mix(value):
    """Only a complete, bounded five-category allocation can affect ordering."""
    return (
        isinstance(value, dict)
        and set(value) == set(CONTENT_TYPES)
        and all(type(weight) is int and 0 <= weight <= 100 for weight in value.values())
        and sum(value.values()) == 100
    )


def category_metadata(content_type, publication):
    """Attach the chosen purpose to an already verified wire projection.

    Every purpose retains its semantic label when delivered with a quote card.
    """
    native = bool(publication.get("quote_id"))
    kind = content_type if content_type in CONTENT_TYPES else "other"
    basis = "editorial_category_v2" if kind != "other" else "unclassified_v2"
    return {"version": CATEGORY_VERSION, "content_type": kind,
            "native_quote": native, "label_basis": basis}


def normalized_category(content_type, label_basis=None):
    """Normalize stored analytics labels without inventing historical purpose."""
    unknown = content_type not in (*CONTENT_TYPES, "other") or legacy_format_basis(label_basis)
    return {
        "content_type": "other" if unknown else content_type,
        "legacy_content_type": content_type if unknown else None,
        "legacy_category_unknown": unknown,
    }


def legacy_format_basis(label_basis):
    """A format heuristic of any version cannot establish editorial purpose."""
    return isinstance(label_basis, str) and label_basis.startswith("format_heuristic")


def post_category(post, *, legacy_if_unpinned=True):
    """Read a purpose label and verify its format against the stored publication.

    A legacy link or question mark is not a newly classified sample. Invalid
    publication markers remain errors for callers that reconcile real posts.
    """
    publication = publication_for(post, legacy_if_unpinned=legacy_if_unpinned)
    stored = _evidence(post).get("content_category")
    if isinstance(stored, dict) and type(stored.get("version")) is int:
        version, kind, basis = (stored.get(key) for key in ("version", "content_type", "label_basis"))
        if (type(stored.get("native_quote")) is bool
                and ((version == CATEGORY_VERSION and basis == "editorial_category_v2" and kind in CONTENT_TYPES)
                     or (version == 1 and basis == "editorial_category_v1" and kind in LEGACY_SEMANTIC_TYPES))):
            result = category_metadata(kind, publication)
            result["label_basis"] = basis
            return result
    result = category_metadata(None, publication)
    if isinstance(stored, dict) and isinstance(stored.get("content_type"), str):
        result.update(legacy_content_type=stored["content_type"], legacy_category_unknown=True)
        if stored.get("version") == 1:
            result["label_basis"] = "legacy_category_unknown_v1"
    return result
