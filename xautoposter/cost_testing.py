"""Shared local-test metering; no provider calls outside the supplied transport."""

import time

from .ai import ContentResponseError, usage_cost
from .models import MODEL_PROFILES

RUN_CAP = 0.10


class MeteredHTTP:
    """Keep only safe token counters; discard response bodies and auth headers from reports."""

    def __init__(self, http, model):
        self.http, self.model = http, model
        self.records, self.stage = [], None

    def json(self, url, **kwargs):
        started = time.monotonic()
        kwargs["attempts"] = 1
        result, headers = self.http.json(url, **kwargs)
        if kwargs.get("payload") is not None:
            record = {"stage": self.stage, "elapsed_seconds": round(time.monotonic() - started, 3)}
            try:
                usage = result.get("usage") if isinstance(result, dict) else None
                cost, inputs, outputs, billing = usage_cost(usage, MODEL_PROFILES[self.model], self.model)
                details = usage.get("input_tokens_details", {})
                reasoning = usage.get("output_tokens_details", {}).get("reasoning_tokens")
                if type(reasoning) is not int or not 0 <= reasoning <= outputs:
                    reasoning = None
                record.update(input_tokens=inputs, output_tokens=outputs,
                              cached_input_tokens=details.get("cached_tokens"),
                              cache_write_tokens=details.get("cache_write_tokens"),
                              reasoning_tokens_already_in_output=reasoning,
                              cost_or_upper_bound_usd=round(cost, 8), billing_status=billing)
            except (ContentResponseError, AttributeError, TypeError):
                record["billing_status"] = "usage_unconfirmed"
            tier = result.get("service_tier") if isinstance(result, dict) else None
            record["standard_tier_confirmed"] = tier in ("default", "standard")
            record["service_tier_reported"] = tier if tier in (
                "default", "standard", "flex", "priority", "fast", "ultrafast"
            ) else None
            self.records.append(record)
        return result, headers


class LimitedLedger:
    def __init__(self, db, start, issued, *, budget_limits_enabled=True):
        self.db, self.start, self.issued = db, start, issued
        self.budget_limits_enabled = budget_limits_enabled is not False

    def guarded_reserve(self, provider, stage, model, cost, now, limits):
        call_id = self.db.guarded_reserve(provider, stage, model, cost, now,
                                         self.reservation_limits(limits))
        self.issued.add(call_id)
        return call_id

    def reservation_limits(self, limits):
        return [*limits, (self.start, RUN_CAP, "cost")] if self.budget_limits_enabled else list(limits)

    def __getattr__(self, name):
        return getattr(self.db, name)


