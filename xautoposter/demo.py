"""Synthetic fixtures; never invoke external services or use operator secrets."""

import copy
from datetime import timedelta

from .buffer import AmbiguousDelivery, QueueFull
from .publication import publication_for
from .util import digest, iso, normalize, parse_date

# Invented fixture events, clearly separated from factual public news.
FIXTURES = [
    (
        "Atlas storage",
        "Atlas opened a public archive of satellite calibration records.",
        "Atlas opened its calibration archive. Analysis: outside researchers can now inspect the measurement assumptions instead of treating them as a black box.",
    ),
    (
        "Birch transit",
        "Birch published an open dataset describing accessibility at station entrances.",
        "Birch's station entrance dataset adds accessibility detail. Analysis: route tools could become more useful if they evaluate the full entrance path.",
    ),
    (
        "Cedar science",
        "Cedar released the materials protocol alongside its laboratory report.",
        "Cedar released a materials protocol with its lab report. Analysis: a reproducible procedure is a better starting point for scrutiny than a headline result.",
    ),
    (
        "Delta energy",
        "Delta disclosed the boundary assumptions used in its energy accounting method.",
        "Delta disclosed its energy accounting boundaries. Analysis: comparison depends on what a method includes; the assumptions deserve as much attention as the total.",
    ),
    (
        "Elm education",
        "Elm shared a public rubric for reviewing educational resources.",
        "Elm shared its resource review rubric. Analysis: visible criteria let teachers judge whether the process matches their classroom needs.",
    ),
    (
        "Fir software",
        "Fir added a data export option to its public documentation service.",
        "Fir added a documentation data export option. Analysis: portability may matter more than a polished interface when teams need to change their tooling.",
    ),
    (
        "Grove water",
        "Grove published maintenance notes for its water monitoring sensors.",
        "Grove published sensor maintenance notes. Analysis: interpreting water measurements requires knowing how the instrument was maintained, not just seeing a plotted trend.",
    ),
    (
        "Hazel mapping",
        "Hazel opened its map correction history for public inspection.",
        "Hazel's map correction history is now inspectable. Analysis: seeing past corrections helps readers understand where an apparently precise map may still be uncertain.",
    ),
]

ZH_BODIES = [
    "Atlas 开放了卫星校准记录。我的判断：有了测量假设，外部研究者才能检查结果的基础；开放记录比只公布结论更有用。",
    "Birch 发布车站入口无障碍数据。我的判断：路线是否方便，不能只看车站的位置，还要看从入口到站台的实际路径。",
    "Cedar 随实验报告公布了材料操作流程。我的判断：看到结论之后，先看看别人能否重复这套过程，比只盯着亮眼结果更有用。",
    "Delta 公开了能源核算的边界假设。我的判断：比较不同结果之前，得先确认它们算了哪些环节，别把口径差异当成效果差异。",
    "Elm 公开了教育资源审核标准。我的判断：标准透明后，老师才有机会判断这套筛选方式是否适合自己的课堂。",
    "Fir 给文档服务增加数据导出。我的判断：换工具时能否带走内容，有时比界面是否漂亮更值得关注。",
    "Grove 公布了水质传感器维护记录。我的判断：读测量结果时，别漏了仪器如何维护；背景信息会影响我们理解数据。",
    "Hazel 开放了地图修正历史。我的判断：看看哪些地方改过，才能理解一张看似精确的地图还可能有哪些不确定性。",
]


def news_fixtures(now, batch=0, count=5):
    items = []
    for index in range(count):
        title, summary, body = FIXTURES[index % len(FIXTURES)]
        title = f"Synthetic {title} event {batch}-{index}"
        url = f"https://fixture.example/event/{batch}/{index}"
        items.append(
            {
                "id": digest(url),
                "source_id": "fixture",
                "url": url,
                "title": title,
                "summary": summary,
                "published_at": iso(now - timedelta(minutes=20)),
                "trust": 0.95,
                "primary_source": 1,
                "publisher": "Synthetic fixture publisher",
                "title_hash": digest(normalize(title)),
            }
        )
    return items


class FixtureCollector:
    def __init__(self, batch=0, count=5):
        self.batch, self.count, self.errors = batch, count, []

    def collect(self, now):
        return news_fixtures(now, self.batch, self.count)


class FixtureAI:
    def __init__(self, language="en"):
        self.calls = 0
        self.language = language

    def rank(self, news, recent, now):
        self.calls += 1
        return [
            {
                "key": n["title"],
                "label": n["title"],
                "content_type": "hot_take",
                "news_ids": [n["id"]],
                "value_score": 90,
                "relevant": True,
                "timely": True,
                "reliable": True,
                "assessment_reason": "Synthetic fixture only: specific supported reader angle.",
            }
            for n in news
        ]

    def compose(self, clusters, now, recent=None):
        self.calls += 1
        output = []
        for c in clusters:
            n = c["news"][0]
            index = int(n["url"].rsplit("/", 1)[-1])
            body = FIXTURES[index % len(FIXTURES)][2]
            if self.language.startswith("zh"):
                body = ZH_BODIES[index % len(ZH_BODIES)]
            output.append(
                {
                    "key": c["key"],
                    "body": "[DEMO] " + body,
                    "content_type": c.get("content_type", "hot_take"),
                    "claims": [
                        {
                            "statement": n["summary"],
                            "source_id": n["id"],
                            "quote": n["summary"],
                        }
                    ],
                }
            )
        return output

    def audit(self, drafts, recent, now):
        self.calls += 1
        return [
            {
                "key": d["key"],
                "quality_score": 92,
                "all_facts_supported": True,
                "safe": True,
                "original": True,
                "relevant": True,
                "duplicate": False,
                "style_issue": "none",
                "reason": "Synthetic fixture approval",
            }
            for d in drafts
        ]


class FixtureBuffer:
    channel = "fixture-channel"

    def __init__(self):
        self.remote = []
        self.create_calls = 0
        self.mode = "ok"
        self.paused = False

    def snapshot(self, now, since):
        for p in self.remote:
            if p["status"] == "scheduled" and parse_date(p["dueAt"]) <= now:
                p["status"] = "sent"
                p["sentAt"] = p["dueAt"]
        return {
            "channel": {"timezone": "Asia/Shanghai", "isQueuePaused": self.paused},
            "queue": copy.deepcopy(
                [p for p in self.remote if p["status"] in ("scheduled", "sending")]
            ),
            "posts": copy.deepcopy(self.remote),
        }

    def daily_limits(self, day, now):
        return {"limit": 100, "isAtLimit": False, "scheduled": 0, "sent": 0}

    def create(self, post, due, now):
        self.create_calls += 1
        if self.mode == "full":
            raise QueueFull()
        if self.mode == "timeout_absent":
            raise AmbiguousDelivery()
        publication = publication_for(post)
        remote = {
            "id": "fixture-" + str(self.create_calls),
            "text": publication["text"],
            "channelId": self.channel,
            "status": "scheduled",
            "dueAt": iso(due),
            "createdAt": iso(now),
            "sentAt": None,
        }
        if publication["quote_id"]:
            remote["metadata"] = {"__typename": "TwitterPostMetadata", "retweet": {
                "id": publication["quote_id"], "url": publication["quote_url"],
            }}
        self.remote.append(remote)
        if self.mode == "timeout_accepted":
            raise AmbiguousDelivery()
        return copy.deepcopy(remote)
