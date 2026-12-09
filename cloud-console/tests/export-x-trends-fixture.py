"""Regenerate Node contract data from actual Python adapters and fake test APIs."""

import copy
import json
import sys
from datetime import timedelta
from pathlib import Path

APP = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tests"))

from test_x_trends import API, KEY, NOW, config, response, tweet  # noqa: E402
from xautoposter.util import iso  # noqa: E402
from xautoposter.x_trends import collect_sample, public_report, report_to_news  # noqa: E402


def main():
    cfg, cases = config(), []

    def append(name, report, now=NOW):
        public = public_report(report, cfg, now)
        news, contexts = report_to_news(report, cfg, now)
        settings = cfg["x_tracking"]
        expected = {key: settings[key] for key in (
            "enabled", "scope", "max_snapshot_age_hours", "lookback_hours", "minimum_sample_minutes")}
        expected.update(scope_hash=report["scope_hash"], config_fingerprint=report["config_fingerprint"])
        cases.append({"name": name, "now": iso(now), "report": report, "expected": expected,
                      "python_public": public, "candidate_count": len(news), "candidate_context": contexts})

    baseline = collect_sample(cfg, API(response()), KEY, NOW)
    assert baseline["status"] == "sampled"
    append("first_complete", baseline)
    missing_views = tweet()
    missing_views["public_metrics"].pop("impression_count")
    append("first_missing_views", collect_sample(cfg, API(response([missing_views])), KEY, NOW))
    missing_likes = tweet()
    missing_likes["public_metrics"].pop("like_count")
    append("first_missing_likes", collect_sample(cfg, API(response([missing_likes])), KEY, NOW))
    later = NOW + timedelta(hours=1)
    growing = collect_sample(cfg, API(response([
        tweet(likes=60, reposts=7, replies=4, quotes=2, views=1400)])), KEY, later, baseline)
    assert len(growing["records"][0]["observations"]) == 2
    append("second_valid_growth", growing, later)
    decreasing = collect_sample(cfg, API(response([
        tweet(likes=20, reposts=3, replies=2, quotes=1, views=900)])), KEY, later, baseline)
    assert decreasing["records"][0]["growth"] is None
    assert len(decreasing["records"][0]["observations"]) == 1
    append("decreasing_counters_reset_baseline", decreasing, later)
    forged = copy.deepcopy(decreasing)
    forged["records"][0]["observations"].insert(0, baseline["records"][0]["observations"][0])
    append("decreasing_two_observations_is_invalid", forged, later)
    append("expired_snapshot", baseline, NOW + timedelta(hours=4))
    assert all(KEY not in json.dumps(case) for case in cases)
    value = {"source": "Python xautoposter.x_trends.collect_sample, report_to_news and public_report "
                       "using test_x_trends.API fixtures only", "cases": cases}
    target = Path(__file__).with_name("x-trends.fixture.json")
    target.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"fixture_cases": len(cases), "external_network_calls": 0,
                      "credential_reads": 0, "database_calls": 0}))


if __name__ == "__main__":
    main()
