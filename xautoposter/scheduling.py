from datetime import datetime, timedelta
import hashlib
import random
import re
from zoneinfo import ZoneInfo

from .util import UTC, parse_date


QUIET_MINUTES = 5 * 60
ACTIVE_MINUTES = 24 * 60 - QUIET_MINUTES


def validate_cron(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9*,/\- ]+", value):
        raise ValueError("Use a numeric five-field UTC cron")
    fields = value.split()
    if len(fields) != 5:
        raise ValueError("Use a numeric five-field UTC cron")
    for field, (low, high) in zip(fields, ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))):
        for item in field.split(","):
            match = re.fullmatch(r"(\*|[0-9]+(?:-[0-9]+)?)(?:/([0-9]+))?", item)
            if not match or (match[2] is not None and int(match[2]) < 1):
                raise ValueError("Invalid cron range or step")
            if match[1] != "*":
                bounds = [int(part) for part in match[1].split("-")]
                if not low <= bounds[0] <= bounds[-1] <= high:
                    raise ValueError("Cron field outside its valid range")


def bucket_key(now, cfg):
    interval = cfg["schedule"]["interval_hours"] * 3600
    return str(int(now.timestamp()) // interval)


def _random_slot_candidates(schedule):
    """Disjoint windows on the active part of a day, before inserting its break."""
    count, gap = schedule["daily_target"], schedule["minimum_gap_minutes"]
    if type(count) is not int or not 1 <= count <= 20 or type(gap) is not int or gap < 1:
        raise ValueError("Invalid random daily target or minimum gap")
    # The centres are at most one minute uneven for non-divisors of 1140.
    # A symmetric bound based on their smallest distance works for every
    # pair of independently generated days, including their midnight gap:
    # inserting the break can only increase the compressed-day minimum.
    jitter = (ACTIVE_MINUTES // count - gap) // 2
    if count == 15:
        # Preserve the existing profile's maximum of five posts per rolling
        # six hours: five 76-minute steps minus two 10-minute jitters >= 360.
        jitter = min(jitter, 10)
    if jitter < 1:
        raise ValueError("Random daily slots need space beyond the minimum gap")
    candidates = []
    for index in range(count):
        centre = (index * ACTIVE_MINUTES + ACTIVE_MINUTES // 2) // count
        minutes = [
            minute
            for minute in range(centre - jitter, centre + jitter + 1)
            if 0 <= minute < ACTIVE_MINUTES and minute % 60 != 0
        ]
        if len(minutes) < 2:
            raise ValueError("Random daily slots need multiple non-hour times per window")
        candidates.append(minutes)
    return candidates


def _daily_random(date, schedule):
    material = "random-daily-v2:" + date.isoformat() + ":" + schedule["random_seed"].lower()
    return random.Random(int.from_bytes(hashlib.sha256(material.encode("ascii")).digest(), "big"))


def _hhmm(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


def daily_quiet_window(date, cfg):
    """The stable local 5-hour break; end may be 24:00. Fixed mode has no break."""
    schedule = cfg["schedule"]
    validate_schedule_mode(schedule)
    if schedule.get("mode", "fixed") == "fixed":
        return None
    start = _daily_random(date, schedule).randrange(ACTIVE_MINUTES + 1)
    return {
        "start": _hhmm(start),
        "end": _hhmm(start + QUIET_MINUTES),
        "duration_minutes": QUIET_MINUTES,
    }


def validate_schedule_mode(schedule):
    mode = schedule.get("mode", "fixed")
    if mode not in ("fixed", "random_daily"):
        raise ValueError("Unknown schedule mode")
    if mode == "random_daily":
        seed = schedule.get("random_seed")
        if not isinstance(seed, str) or not re.fullmatch(r"[0-9a-fA-F]{32,128}", seed):
            raise ValueError("Random daily schedule needs a 32..128 character hex seed")
        _random_slot_candidates(schedule)


def daily_slots(date, cfg):
    """Return stable HH:MM times for one local date, without provider calls."""
    schedule = cfg["schedule"]
    validate_schedule_mode(schedule)
    if schedule.get("mode", "fixed") == "fixed":
        return sorted(schedule["slots"])
    # A reproducible plan makes retries and separate cloud runs use the same
    # date's slots; the date changes the random stream on the following day.
    rng = _daily_random(date, schedule)
    # Keep the whole break in this local date. Draw it once from the same
    # versioned stream on every retry, including independent cloud previews.
    quiet_start = rng.randrange(ACTIVE_MINUTES + 1)
    return [
        _hhmm(minute + (QUIET_MINUTES if minute >= quiet_start else 0))
        for minute in (rng.choice(options) for options in _random_slot_candidates(schedule))
    ]


def slots_between(now, cfg, existing):
    s = cfg["schedule"]
    tz = ZoneInfo(s["timezone"])
    earliest = now + timedelta(minutes=s["lead_minutes"])
    end = now + timedelta(hours=s.get("lookahead_hours", s["interval_hours"]))
    busy = [dt for x in existing if (dt := parse_date(x))]
    result = []
    for delta in range(3):
        date = now.astimezone(tz).date() + timedelta(days=delta)
        for hhmm in daily_slots(date, cfg):
            h, m = map(int, hhmm.split(":"))
            local = datetime(date.year, date.month, date.day, h, m, tzinfo=tz)
            due = local.astimezone(UTC)
            # Skip nonexistent DST slots; fold=0 makes fall-back slots occur once.
            if due.astimezone(tz).replace(tzinfo=None) != local.replace(tzinfo=None):
                continue
            if earliest <= due < end and all(
                abs((due - b).total_seconds()) >= s["minimum_gap_minutes"] * 60 for b in busy
            ):
                result.append(due)
                busy.append(due)
    return sorted(result)


def counts_by_day(db, remote, cfg):
    tz = ZoneInfo(cfg["schedule"]["timezone"])

    def count(posts, local=False):
        days = {}
        for p in posts:
            status = p["status"]
            if status not in (
                "scheduled",
                "sending",
                "sent",
                "queued",
                "published",
                "uncertain",
            ):
                continue
            value = (
                (p.get("published_at") if local else p.get("sentAt"))
                if status in ("sent", "published")
                else (p.get("due_at") if local else p.get("dueAt"))
            )
            dt = parse_date(value)
            if dt:
                day = str(dt.astimezone(tz).date())
                days[day] = days.get(day, 0) + 1
        return days

    # Union by provider ID: max(local, remote) undercounts disjoint manual/older posts.
    locals_ = db.posts(["queued", "published", "sending", "uncertain"])
    remote_ids = {p["id"] for p in remote}
    left = count(
        [p for p in locals_ if not p.get("buffer_id") or p["buffer_id"] not in remote_ids], True
    )
    right = count(remote)
    return {day: left.get(day, 0) + right.get(day, 0) for day in left.keys() | right.keys()}
