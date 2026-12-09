"""Bounded performance reads after publishing, sharing its ledger and session.

No new timer, credentials, AI calls or publication mutation. Missing conversion
metrics remain unknown and never authorize a content-mix adjustment.
"""

from datetime import timedelta
import json
import os
from pathlib import Path

from .adaptive_runtime import PublisherAnalyticsStore, runtime_options
from .analytics import AnalyticsError, dated, identifier
from .analytics_cli import inventory
from .analytics_providers import BufferInsights, Options, sync


CONFIG = Path(__file__).resolve().parents[1] / "config/analytics-runtime.json"


def feedback_loader(cfg, publisher, buffer_client, *, settings=None, environ=None):
    """The source-pinned approval controls reads, never the production AI budget."""
    if settings is None:
        settings = json.loads(CONFIG.read_text()) if CONFIG.is_file() else {}
    options = Options(**settings).validate()
    if options.provider != "buffer" or options.daily_reserved_usd or options.per_call_reserved_usd:
        raise AnalyticsError("runtime_only_free_buffer_reads_supported")
    environ = os.environ if environ is None else environ

    def load(now):
        result = {"status": "disabled", "attempted": 0, "completed": 0,
                  "provider": "buffer", "ai_calls": 0, "publications": 0}
        if not options.enabled or not options.daily_calls:
            return result
        if publisher.paused()["paused"]:
            return {**result, "status": "posting_paused"}
        try:
            now = dated(now)
            settings = runtime_options(cfg)
            configured = settings["account_id"] or environ.get("ANALYTICS_ACCOUNT_ID")
            verified_account = getattr(buffer_client, "_x_account_id", None)
            store = PublisherAnalyticsStore(publisher)
            if store.rows("SELECT version FROM analytics_meta") != [{"version": 1}]:
                return {**result, "status": "analytics_not_installed"}
            if not configured:
                accounts = store.rows("SELECT DISTINCT account_id FROM analytics_posts LIMIT 2")
                configured = accounts[0]["account_id"] if len(accounts) == 1 else None
            if not configured or configured != verified_account:
                return {**result, "status": "account_verification_required"}
            account = identifier(configured)
            inventory(store, publisher, account, now, apply=True, new_only=True)
            if publisher.cooldown("buffer", now):
                return {**result, "status": "existing_buffer_cooldown"}
            # Check original shared quota before even reserving a checkpoint.
            # The provider repeats it atomically; publishing always keeps room.
            for period, key, default in ((timedelta(days=1), "daily_request_budget", 90),
                                         (timedelta(days=30), "monthly_request_budget", 2500),
                                         (timedelta(minutes=15), "quarter_hour_request_budget", 90)):
                if publisher.api_total("buffer", now - period)["calls"] >= cfg["buffer"].get(key, default) - options.buffer_headroom:
                    return {**result, "status": "publishing_headroom_reserved"}
            plan = store.plan(account, "buffer", now)
            if plan["stopped"]:
                return {**result, "status": "provider_stopped_reconciliation_required"}
            if not plan["due"]:
                return {**result, "status": "no_due_checkpoints"}
            provider = BufferInsights(buffer_client, personal_insights_approved=True,
                                      headroom=options.buffer_headroom)
            measured = sync(store, account, provider, options, now)
            return {**result, **measured,
                    "status": measured["stopped"] or ("sampled" if measured["completed"] else "waiting_metrics")}
        except AnalyticsError:
            return {**result, "status": "analytics_unavailable"}

    return load
