"""Narrow repairs for known stock feed URLs; operator choices remain intact."""

OLD_CLOUDFLARE_RSS = "https://developers.cloudflare.com/changelog/rss/index.xml"
CLOUDFLARE_RSS = "https://developers.cloudflare.com/changelog/rss/workers-ai.xml"
OLD_CLOUDFLARE_NOTE = "公开官方来源；仅支持机构自身公告/研究主张，不代表独立测评或X热度。政治继续排除，宣传与细微更新必须通过价值审核；RSS字节解析/新鲜供给须在Mac和云端实测。"
CLOUDFLARE_NOTE = "Cloudflare Workers AI官方产品更新，采用按产品拆分的公开RSS；全站旧源在用户Mac超过2MB，当前订阅范围收窄到Workers AI。不是X热度或独立测评证据；政治和价值审核保持，实际响应大小与新鲜度须在Mac/云端实测。"


def cloudflare_feed_scope(source):
    """A fixed URL classification for diagnostics; never expose the URL itself."""
    if source.get("id") != "cloudflare-changelog":
        return None
    return {OLD_CLOUDFLARE_RSS: "global", CLOUDFLARE_RSS: "workers_ai_product"}.get(source.get("url"), "custom")


def migrate_stock_cloudflare(source):
    """Change only the known public stock source, in an already copied config."""
    if (
        source.get("id") != "cloudflare-changelog"
        or source.get("kind") != "rss"
        or source.get("url") != OLD_CLOUDFLARE_RSS
        or source.get("allowed_domains") != ["developers.cloudflare.com"]
        or source.get("publisher") != "Cloudflare"
        or source.get("primary") is not True
        or source.get("token_env")
    ):
        return False
    source["url"] = CLOUDFLARE_RSS
    if source.get("note") == OLD_CLOUDFLARE_NOTE:
        source["note"] = CLOUDFLARE_NOTE
    return True
