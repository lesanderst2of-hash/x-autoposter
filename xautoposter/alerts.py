import logging
import os

from .util import iso

log = logging.getLogger(__name__)


def alert(db, http, kind, message, now):
    db.event(kind, message, now, "error")
    log.error("alert kind=%s message=%s", kind, message)
    if http is None or getattr(http, "offline", False):
        return
    # Only an explicitly configured operator-owned endpoint; never source-supplied URLs.
    target = os.environ.get("ALERT_WEBHOOK_URL", "")
    if target:
        try:
            from urllib.parse import urlsplit

            from .collectors import validate_url

            validate_url(target, [urlsplit(target).hostname])
            http.json(target, payload={"event": kind, "message": message, "time": iso(now)})
        except Exception:
            log.warning("alert_webhook_failed")
