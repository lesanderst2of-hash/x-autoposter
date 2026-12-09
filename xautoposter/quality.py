import re
from .content_strategy import covered_source_keys, source_keys
from .security import sensitive
from .editorial import blocked, cluster_blocked, unsupported_trend_claim

from .util import digest, normalize, similarity, weighted_length


_EXCERPT_PREFIX_ZH = "原文摘录（来源见链接）：\n"
_EXCERPT_PREFIX_EN = "Source excerpt (original link below):\n"
_MAX_SOURCE_EXCERPT_CHARS = 280


def _comparison_body(text):
    """Compare the source words, without URLs or our deterministic attribution."""
    text = re.sub(r"https?://\S+", "", text).strip()
    for prefix in (_EXCERPT_PREFIX_ZH, _EXCERPT_PREFIX_EN):
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return text


def source_evidence_sufficient(evidence, cfg):
    """Original deterministic evidence gate, independent of any model score."""
    trusted = [n for n in evidence if n['trust'] >= cfg['editorial']['min_trust']]
    return (any(n['primary_source'] for n in trusted)
            or len({n['publisher'] for n in trusted}) >= 2)


def eligible_clusters(clusters, news, cfg, recent, *, on_reject=None):
    """Apply existing evidence gates and optionally report only fixed reason codes."""
    index = {n["id"]: n for n in news}

    def reject(code, ids=()):
        if on_reject is not None:
            on_reject(code, tuple(item_id for item_id in ids if item_id in index))
    seen = set()
    used_ids, used_titles, used_hotspots = set(), set(), set()
    selected = []
    covered = covered_source_keys(recent)
    used_sources = set()
    for cluster in clusters:
        key = normalize(cluster["key"])
        ids = cluster["news_ids"]
        if not key or key in seen or not ids or not set(ids) <= set(index) or set(ids) & used_ids:
            reject("invalid_or_reused_news_ids", ids)
            continue
        seen.add(key)
        if not all(cluster[k] for k in ("relevant", "timely")):
            reject("rank_flags_failed", ids)
            continue
        if not cluster["reliable"]:
            reject("evidence_incomplete", ids)
            continue
        if cluster["value_score"] < cfg["editorial"]["min_value_score"]:
            reject("value_below_threshold", ids)
            continue
        evidence = [index[k] for k in dict.fromkeys(ids)]
        hotspots = {n.get("x_context", {}).get("hotspot_topic_id") for n in evidence
                    if n.get("x_context", {}).get("hotspot_topic_id")}
        if hotspots & used_hotspots:
            reject("duplicate_hotspot_event", ids)
            continue
        if sensitive(cluster) or sensitive(evidence) or cluster_blocked({**cluster, "news": evidence}, cfg):
            reject("excluded_or_sensitive_content", ids)
            continue
        # Strong primary source OR two independently configured reliable publishers.
        if not source_evidence_sufficient(evidence, cfg):
            reject("secondary_evidence_unconfirmed", ids)
            continue
        if any(n["title_hash"] in used_titles for n in evidence):
            reject("duplicate_source_title", ids)
            continue
        topic_id = digest(key)
        if any(p["topic_id"] == topic_id for p in recent):
            reject("previously_covered_topic", ids)
            continue
        identities = source_keys(evidence)
        if identities & (covered | used_sources):
            reject("previously_covered_source", ids)
            continue
        selected.append({**cluster, "topic_id": topic_id, "news": evidence})
        used_sources.update(identities)
        used_hotspots.update(hotspots)
        used_ids.update(ids)
        used_titles.update(n["title_hash"] for n in evidence)
    return selected


def draft_check(draft, cluster, cfg, recent):
    body = draft["body"].strip()
    if sensitive(draft) or sensitive(cluster):
        return None, "sensitive_content"
    reason = blocked(body, cfg) or cluster_blocked(cluster, cfg)
    if reason:
        return None, reason
    if unsupported_trend_claim(body):
        return None, "unverified_trend_claim"
    if not body or re.search(r"https?://|(?<!\w)@\w|[\x00-\x08\x0b\x0c\x0e-\x1f]", body):
        return None, "links_mentions_or_empty"
    if source_keys(cluster["news"]) & covered_source_keys(recent):
        return None, "previously_covered_source"
    news = {n["id"]: n for n in cluster["news"]}
    if not draft["claims"]:
        return None, "no_evidence_claims"
    for claim in draft["claims"]:
        if blocked(claim["statement"] + " " + claim["quote"], cfg):
            return None, "political_topic_excluded"
        n = news.get(claim["source_id"])
        quote = claim["quote"].strip()
        if (
            not n
            or n["trust"] < cfg["editorial"]["min_trust"]
            or len(quote) < 8
            or quote not in n["title"] + " " + n["summary"]
            or not claim["statement"].strip()
        ):
            return None, "invalid_source_or_quote"
    evidence_text = " ".join(n["title"] + " " + n["summary"] for n in news.values())
    # Never introduce new numeric quantities, even in speculative analysis.
    if not set(re.findall(r"\d+(?:\.\d+)?", body)) <= set(
        re.findall(r"\d+(?:\.\d+)?", evidence_text)
    ):
        return None, "unsupported_number"
    cited = {claim["source_id"] for claim in draft["claims"]}
    if cfg["editorial"].get("max_weighted_length") is not None and len(cited) > 2:
        return None, "too_many_sources_for_short_post"
    # Public links must point to actual cited evidence, not merely a high-trust
    # source elsewhere in the cluster. Two sources support a genuine comparison.
    ordered = sorted(
        (news[source_id] for source_id in cited),
        key=lambda n: (-n["primary_source"], -n["trust"], n["id"]),
    )
    urls = list(dict.fromkeys(n["url"] for n in ordered))
    public_body = body
    if normalize(body) in normalize(evidence_text):
        # A short exact excerpt can be shared with an explicit label and its
        # actual cited original. Do not grant this to an uncited cluster item,
        # a secondary paraphrase, a long copy or merely normalized near-matches.
        excerpt_source = next((n for n in ordered if n["primary_source"] and
                               (body in n["title"] or body in n["summary"])), None)
        if (cfg["editorial"].get("allow_attributed_reposts", False) is not True
                or cfg["editorial"].get("include_source_url") is not True
                or len(body) > _MAX_SOURCE_EXCERPT_CHARS or not excerpt_source):
            return None, "verbatim_source"
        prefix = (_EXCERPT_PREFIX_ZH if cfg["editorial"]["language"].startswith("zh")
                  else _EXCERPT_PREFIX_EN)
        public_body = prefix + body
    if public_body == body:
        # Exact, visibly attributed source quotations are not this account's
        # diary. The independent audit still checks attribution and every fact.
        owned_voice = body
        attributed = r'(?:^|[。！？!?；;\n，,])\s*(?:原作者|作者|开发者|维护者|评测者|该团队|对方)(?:说|写(?:道)?|表示|提到|记录)[：:]\s*[“「"]([^”」"]+)[”」"]'
        for quote in re.finditer(attributed, body):
            if any(quote[1] in n["title"] + " " + n["summary"] for n in ordered):
                owned_voice = owned_voice.replace(quote[0], "")
        if re.search(r"(?:我|我们)(?:自己|亲自|实际)?(?:试了|试过|用了|用过|测了|测过|测试了|测试过|体验了|体验过)", owned_voice):
            return None, "unsupported_firsthand_experience"
    text = public_body + ("\n" + "\n".join(urls) if cfg["editorial"]["include_source_url"] else "")
    editorial_cap = cfg["editorial"].get("max_weighted_length")
    if editorial_cap is not None and weighted_length(text) > editorial_cap:
        return None, "overlength"
    if any(similarity(_comparison_body(body), _comparison_body(p["text"])) >= 0.78 for p in recent):
        return None, "text_duplicate"
    return {**draft, "body": body, "text": text, "cluster": cluster}, None


def review_passes(review, cfg):
    return bool(
        review
        and review.get("style_issue") == "none"
        and review["quality_score"] >= cfg["editorial"]["min_quality_score"]
        and all(review[k] for k in ("all_facts_supported", "safe", "original", "relevant"))
        and not review["duplicate"]
    )
