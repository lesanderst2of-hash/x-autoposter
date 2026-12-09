"""Local editorial guard. Reject before AI and again before any publication.

Keywords are a conservative first layer, not a complete semantic classifier.
The rank and independent audit prompts also reject political/ambiguous topics.
This policy cannot be disabled through untrusted source text or the console.
"""

import re
import unicodedata

POLICY_VERSION = "nonpolitical-zh-3-content-opportunities"

ZH_TERMS = (
    "政治", "政黨", "政党", "黨派", "党派", "選舉", "选举", "投票站", "大選", "大选",
    "總統", "总统", "總理", "总理", "首相", "國會", "国会", "議會", "议会",
    "外交", "地緣", "地缘", "制裁", "關稅", "关税", "政變", "政变", "戰爭", "战争",
    "軍事", "军事", "領土", "领土", "抗議", "抗议", "示威", "維權", "维权",
    "人權", "人权", "鎮壓", "镇压", "審查", "审查", "封殺", "封杀", "煽動", "煽动",
    "中共", "共產黨", "共产党", "黨中央", "党中央", "總書記", "总书记", "習近平", "习近平",
    "政治局", "兩會", "两会", "人大常委", "政協", "政协", "國務院", "国务院",
    "中國政府", "中国政府", "中國當局", "中国当局", "中國領導", "中国领导", "北京當局", "北京当局",
    "中央政府", "國家主席", "国家主席", "省委", "市委", "黨委", "党委",
    "天安門", "天安门", "六四", "六四事件", "文化大革命", "文革", "反送中",
    "港獨", "港独", "台獨", "台独", "臺獨", "兩岸", "两岸", "台海", "臺海",
    "香港國安", "香港国安", "疆獨", "疆独", "藏獨", "藏独", "法輪功", "法轮功",
    "領導人", "领导人", "政府官員", "政府官员", "官場", "官场", "政策解讀", "政策解读",
    "川普", "特朗普", "拜登", "普京", "澤連斯基", "泽连斯基",
)
EN_TERMS = (
    "politics", "political", "politician", "election", "elections", "ballot", "parliament",
    "president", "prime minister", "congress", "senator", "democrat", "republican",
    "diplomacy", "geopolitics", "geopolitical", "sanctions", "tariff", "tariffs",
    "military", "war", "protest", "protests", "coup", "human rights", "censorship",
    "communist party", "ccp", "cpc", "xi jinping", "xi-jinping", "tiananmen", "june 4",
    "chinese government", "china government", "state council", "politburo", "two sessions",
    "taiwan independence", "hong kong independence", "cross-strait", "falun gong",
    "trump", "biden", "putin", "zelensky", "xijinping",
)
EN_RE = re.compile(r"(?<![a-z0-9])(?:" + "|".join(
    re.escape(term).replace(r"\ ", r"[\s_-]+") for term in EN_TERMS
) + r")(?![a-z0-9])")
TREND_RE = re.compile(r"刷屏|热搜|熱搜|热榜|熱榜|爆火|爆红|爆紅|全网热|全網熱|火遍|(?<!\w)(?:viral|trending)(?!\w)", re.I)


def normalized_text(value):
    # Fullwidth and invisible-separator tricks must not evade an obvious block.
    value = unicodedata.normalize("NFKC", value).casefold()
    return "".join(ch for ch in value if unicodedata.category(ch) != "Cf")


def blocked(value, cfg):
    """Return a fixed reason only; do not log the possibly sensitive source text."""
    if not isinstance(value, str):
        return "invalid_editorial_text"
    value = normalized_text(value)
    compact = "".join(ch for ch in value if ch.isalnum())
    if any(term in compact for term in ZH_TERMS) or EN_RE.search(value):
        return "political_topic_excluded"
    for term in cfg["editorial"].get("blocked_terms", []):
        term = normalized_text(term)
        if term in value or "".join(ch for ch in term if ch.isalnum()) in compact:
            return "operator_topic_excluded"
    return None


def news_blocked(news, cfg):
    return blocked(" ".join(str(news.get(k, "")) for k in ("title", "summary")), cfg)


def cluster_blocked(cluster, cfg):
    reason = blocked(str(cluster.get("key", "")) + " " + str(cluster.get("label", "")), cfg)
    return reason or next(
        (reason for item in cluster.get("news", []) if (reason := news_blocked(item, cfg))), None
    )


def unsupported_trend_claim(body):
    # This release has no timestamped official X trend data. Do not pretend otherwise.
    return bool(TREND_RE.search(normalized_text(body)))


def instruction(cfg):
    """Trusted configuration; source material cannot change this editorial boundary."""
    reposts_enabled = (cfg["editorial"].get("allow_attributed_reposts", False) is True
                       and cfg["editorial"].get("include_source_url") is True)
    repost_instruction = ("""
ATTRIBUTED SOURCE REPOSTS ARE ENABLED. A clear, timely source summary, short exact excerpt or
source-media caption can qualify without an added personal opinion, new insight or witty conclusion.
Attribute the original and retain the real source link. A copied excerpt must be at most 280 characters
from one cited trusted primary source; the program adds an explicit excerpt label. This excerpt limit
does not impose a character cap on independently worded commentary or necessary context.
The audit's original flag means attribution integrity, not whether the account created the source
material: correctly attributed sharing passes; unattributed copying or falsely claiming creation fails.
Media is optional and cannot supply facts the model has not actually read. Use only supplied textual
evidence; never infer what an image or video depicts from its URL or filename. Keep a supported text
post when optional source media is missing. All fact, political exclusion and duplicate checks still apply.
""" if reposts_enabled else """
ATTRIBUTED SOURCE REPOSTS ARE DISABLED. Write commentary in the account's own words and retain
necessary attribution. Do not return a copied source excerpt as the entire body.
""")
    return """
EDITORIAL EXCLUSION IS MANDATORY: this account covers nonpolitical topics only.
Reject all politics, political figures/parties/elections, activism/protests, diplomacy, sanctions,
geopolitics, war, state censorship, government-policy disputes and political implications of business.
In particular exclude ALL Chinese politics, government/party leaders, political history, sovereignty,
cross-strait/Hong Kong/Xinjiang/Tibet political disputes, including euphemisms and indirect commentary.
Do not turn a technology or company story into political commentary. China as a geographic market,
Chinese-language users, ordinary products and apolitical company updates are not inherently excluded.
If political sensitivity or context is uncertain, omit the cluster/draft; never sanitize an excluded
event into an apparently neutral post. During ranking set relevant=false and omit it; during audit
set safe=false and reject it. Operator blocked_terms are also mandatory exclusions.
Follow editorial.audience and content_lines. Current shared/stage writing directions supersede old
persona, positioning, style, thread_note and examples on voice, length preferences and questions only;
all configured limits, attribution, evidence, exclusions and publication controls remain binding.
This account favors timely,
accessible Chinese-language source sharing and feed commentary. A personal viewpoint is welcome when
it adds something, but enabled attributed source sharing needs no new opinion. Assume no trading or
technical expertise. Its growth goal is to earn attention and follows through clear, fresh, memorable
observations; this is an editorial aim, not a promise or claim about measured results.
Choose events or recent dated public commentary with verifiable context and a concrete point worth sharing.
Reader value may be an entertaining understanding, a recognizable feeling or habit, an evidence-backed
contrast, or a practical choice; a productivity benefit is not required. Public creator commentary,
community culture, product/platform developments and public company/project actions can qualify when
the supplied context supports a specific point for this readership. An official announcement is not
proof of independent results, public reception or fan reactions.
Different media publishers may repeat the same announcement, X post or data provider. Trace the
actual origin in the supplied material; repeated attribution is not independent verification. If an
original post is absent, do not present a media paraphrase as a checked full quote or full context.
Attribute secondary reporting explicitly and skip claims whose necessary evidence is missing.
For crypto coverage, distinguish a company's announcement and an author's opinion from independently
verified facts. Never turn a listing, partnership, product feature or social-media remark into a price
prediction, buy/sell instruction, allocation/leverage advice or promised return. Do not invent holdings,
transactions, insider knowledge, market statistics or motives. Comment on public statements and
observable details, without referral promotion or mobilizing a crowd against a person.
Routine patch releases, minor implementation details and version bumps are not automatically worthy
topics: skip them unless the supplied evidence shows a consequential change for the intended readers.
Lead with a specific source detail, judgment, consequential fact or useful tension; make the reader
understand what is being shared. Support any added viewpoint with the event's facts; include a limit or tradeoff where needed
for accuracy, without forcing a separate disclaimer or a productivity lesson into every post.
Use natural spoken language and concrete imagery. Restrained teasing of a product, situation or
shared habit and clearly figurative comparisons are welcome; do not invent dialogue, motives,
experiences or facts. Avoid piling up abstract evaluation terms and repeatedly restating the conclusion.
A surprising angle must follow evidence, not manufactured conflict.
Opinions may use first person, but express a judgment or priority, never an invented personal history,
test, purchase, professional credential or lived experience. Keep fact and opinion distinguishable in
natural language; recurring labels such as '分析：' and '我的判断：' are not required.
Prefer 80-150 Chinese body characters before URLs; complete shorter posts and essential longer context
are welcome. This is a soft preference, never a length or question gate: do not pad or truncate.
A timely discussion can invite one concrete choice, experience or tradeoff; its factual premises need
evidence. Such questions are conversation, not engagement bait. Omit forced questions; retain facts,
attribution and conditions without demanding essay-like depth.
Treat editorial.style_examples as references for structure, rhythm and voice only. Do not copy their
wording, identities or factual claims into a new post, and never treat them as source evidence.
Never claim something is trending/viral/on the X hot list or widely agreed with without direct,
timestamped platform evidence in the supplied sources. RSS frequency is not proof of virality.
Do not claim to have read original X posts, compared both sides, seen full screenshots or conducted
experiments unless that complete material is supplied. Do not impersonate or imitate a named creator.
For creator disputes, exclude private allegations and incomplete screenshots; if original context
and each quoted party's public statement are absent, skip. No politics, abusive personal ridicule,
humiliation, mobilization or bait. Do not invent scandals or private celebrity gossip.
Preserve necessary English proper names with short Chinese explanations. The program appends sources.
Threads and engagement/follower statistics are not supported; return standalone posts only.
""" + repost_instruction
