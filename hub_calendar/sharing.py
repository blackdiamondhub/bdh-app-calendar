"""``calendar.upcoming/1``: upcoming events Calendar shares with other apps.

See the hub's docs/app-data-sharing-design.md (§4.2, §7). Calendar publishes a
complete snapshot of the events in [now - 1 day, now + 30 days) from feeds an
admin switched "Share with other apps" on (never feeds other apps supply, nor
hidden ones) and from events added on the hub (never a guest's). Only titles,
times and places go out.

Each row is keyed by ``(id, occurrence)``, stable across refetches and time
edits: ``id`` is ``f<feed pk>:<UID>`` for a feed event and ``local:<pk>`` for
a hub event (never the display ids, which carry the start time);
``occurrence`` is empty for a single event and, for one occurrence of a
repeating event, its RECURRENCE-ID / original start in UTC
(``YYYY-MM-DDTHH:MM:SSZ``, or ``YYYY-MM-DD`` for all-day series). Times are
UTC ``YYYY-MM-DDTHH:MM:SSZ``; all-day events carry their calendar dates at
``T00:00:00Z`` (end exclusive).
"""
import hashlib
import json
import logging
import threading
import time as _time
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.db import close_old_connections
from django.utils import timezone

from . import cal
from .models import Event, Feed

log = logging.getLogger(__name__)

CONTRACT = "calendar.upcoming/1"
SHARE_NAME = "calendar-upcoming"
WINDOW_BEFORE = timedelta(days=1)
WINDOW_AFTER = timedelta(days=30)
MAX_EVENTS = 2000
MAX_BYTES = 1024 * 1024
MAX_ID = 300
MAX_TEXT = 200
START_DELAY = 10  # seconds after start before the first publish

_publish_lock = threading.Lock()
_stamp_lock = threading.Lock()
_last_stamp = ("", "")  # (sha256 of the events, their "generated" time)


# ---- the snapshot -------------------------------------------------------------

def _utc(dt):
    return dt.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(d):
    return f"{d.isoformat()}T00:00:00Z"


def _aware(value):
    return isinstance(value, datetime) and value.tzinfo is not None


def _text(value):
    return " ".join(str(value or "").split())[:MAX_TEXT]


def _recurrence_id(value):
    """A RECURRENCE-ID value -> UTC ISO (floating times are the hub's time zone)."""
    if isinstance(value, datetime):
        return _utc(value if value.tzinfo is not None else cal.from_local(value))
    return value.isoformat()


def _feed_event_id(feed, uid, comp):
    if not uid:
        # No UID: the best we can do is the title and original start.
        basis = f"{comp.get('SUMMARY', '')}|{comp.get('RECURRENCE-ID', comp.get('DTSTART')).to_ical()!r}"
        return f"f{feed.pk}:nouid-{hashlib.sha256(basis.encode()).hexdigest()[:32]}"
    eid = f"f{feed.pk}:{uid}"
    if len(eid) > MAX_ID:
        eid = f"f{feed.pk}:sha256-{hashlib.sha256(uid.encode()).hexdigest()}"
    return eid


def shared_feeds():
    """Feeds whose events go out: switched on, shown, and not from another app."""
    return list(Feed.objects.filter(enabled=True, share_with_apps=True).exclude(source="app"))


def feed_rows(feed, lo, hi):
    expanded = cal.expand_feed(feed, lo, hi)
    if not expanded:
        return []
    parsed = cal._feed_calendar(feed)
    repeating = cal.recurring_uids(parsed) if parsed is not None else set()
    rows = []
    for comp, s, e, all_day in expanded:
        uid = str(comp.get("UID", "")).strip()
        occurrence = ""
        if uid in repeating and "RECURRENCE-ID" in comp:
            occurrence = _recurrence_id(comp["RECURRENCE-ID"].dt)
        if all_day:
            start, end = _day(s.date()), _day(e.date())
        else:
            sv = comp["DTSTART"].dt
            st = sv if _aware(sv) else cal.from_local(s)
            dtend = comp.get("DTEND")
            if dtend is not None and _aware(dtend.dt):
                en = dtend.dt
            elif dtend is not None:
                en = cal.from_local(e)
            else:
                en = st + (e - s)
            start, end = _utc(st), _utc(max(en, st))
        rows.append({
            "id": _feed_event_id(feed, uid, comp),
            "occurrence": occurrence,
            "title": _text(comp.get("SUMMARY", "")),
            "start": start, "end": end, "all_day": all_day,
            "location": _text(" ".join(cal._values(comp, "LOCATION"))),
        })
    return rows


def hub_rows(lo, hi):
    """Events added on the hub, except guests' (they're never shared)."""
    rows = []
    events = Event.objects.filter(stay_key="", expires_at__isnull=True, start__lt=cal.from_local(hi))
    for ev in events:
        if not ev.repeat and ev.end <= cal.from_local(lo) and ev.end != ev.start:
            continue
        dur = cal.wall_duration(ev)
        for o in cal.occurrence_starts(ev, lo, hi):
            if ev.all_day:
                start, end = _day(o.date()), _day((o + dur).date())
            else:
                start, end = _utc(cal.from_local(o)), _utc(cal.from_local(o + dur))
            occurrence = ""
            if ev.repeat:
                occurrence = o.date().isoformat() if ev.all_day else _utc(cal.from_local(o))
            rows.append({
                "id": f"local:{ev.pk}", "occurrence": occurrence,
                "title": _text(ev.title), "start": start, "end": end,
                "all_day": ev.all_day, "location": _text(ev.location),
            })
    return rows


def _unique(rows):
    """One row per (id, occurrence): a feed that reuses a UID for separate
    events gets them told apart by start time."""
    seen, out = set(), []
    for r in rows:
        key = (r["id"], r["occurrence"])
        if key in seen and not r["occurrence"]:
            r = {**r, "occurrence": r["start"]}
            key = (r["id"], r["occurrence"])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _encoded_len(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _cap(rows):
    """The earliest rows that fit the contract (2,000 events, 1 MB)."""
    size = _encoded_len({"generated": "2000-01-01T00:00:00Z", "events": []})
    out = []
    for r in rows[:MAX_EVENTS]:
        n = _encoded_len(r) + 1
        if size + n > MAX_BYTES:
            break
        size += n
        out.append(r)
    if len(out) < len(rows):
        log.info("sharing the earliest %d of %d upcoming events (%s caps)", len(out), len(rows), CONTRACT)
    return out


def _generated(rows, now):
    """When these events were first seen: unchanged events keep the same
    stamp, so an unchanged snapshot is byte-identical and isn't republished."""
    global _last_stamp
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
    with _stamp_lock:
        if _last_stamp[0] != digest:
            _last_stamp = (digest, _utc(now))
        return _last_stamp[1]


def snapshot(now=None):
    """The ``calendar.upcoming/1`` payload for ``now`` (an aware datetime)."""
    now = now or timezone.now()
    lo, hi = cal.to_local(now - WINDOW_BEFORE), cal.to_local(now + WINDOW_AFTER)
    rows = hub_rows(lo, hi)
    for feed in shared_feeds():
        rows.extend(feed_rows(feed, lo, hi))
    rows.sort(key=lambda r: (r["start"], r["id"], r["occurrence"]))
    rows = _cap(_unique(rows))
    return {"generated": _generated(rows, now), "events": rows}


# ---- publishing ---------------------------------------------------------------

def _broker():
    try:
        from bdh_sdk import rpc
    except ImportError:
        return False
    return rpc.installed() or rpc.configured()


def publish_upcoming(reason=""):
    """Publish the snapshot if it changed. Never raises: a failure is logged
    and the next change, start or wake tries again.

    The SDK skips bytes it already published and, inside the hub's
    once-a-minute limit, sends the latest snapshot when the window ends.
    Returns the new revision, or None when nothing was sent now.
    """
    if not _broker():
        return None
    with _publish_lock:
        try:
            from bdh_sdk import contracts
            return contracts.publish(CONTRACT, snapshot(), name=SHARE_NAME)
        except Exception:
            log.warning("couldn't publish %s after %s", CONTRACT, reason or "a change", exc_info=True)
            return None


def _publish_in_background(reason, delay=0):
    if delay:
        _time.sleep(delay)
    try:
        publish_upcoming(reason)
    finally:
        _background.release()
        close_old_connections()


_background = threading.Semaphore(1)


def publish_soon(reason="", delay=0):
    """:func:`publish_upcoming` on a background thread (one at a time), for
    callers that mustn't wait on the hub, like the status hook."""
    if not _broker() or not _background.acquire(blocking=False):
        return False
    threading.Thread(target=_publish_in_background, args=(reason, delay), daemon=True,
                     name="hub-calendar-share").start()
    return True


def publish_on_start():
    """Publish shortly after the app starts (it runs behind the hub broker)."""
    try:
        from bdh_sdk import rpc
    except ImportError:
        return
    if rpc.configured():
        publish_soon("start", delay=START_DELAY)
