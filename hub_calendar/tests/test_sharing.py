"""calendar.upcoming/1: what Calendar shares with other apps (hub_calendar.sharing)."""
import json
import re
import threading
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from hub_calendar import cal, sharing
from hub_calendar.models import Event, Feed

TZ = {"timezone": "America/New_York"}
NOW = datetime(2026, 12, 3, 17, 0, tzinfo=dt_timezone.utc)
UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def utc(s):
    return datetime.fromisoformat(s).replace(tzinfo=dt_timezone.utc)


def stamp(dt):
    return dt.strftime("%Y%m%dT%H%M%SZ")


def vevent(uid, start, end=None, *extra):
    lines = ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp(NOW)}", f"DTSTART:{stamp(start)}",
             f"DTEND:{stamp(end or start + timedelta(hours=1))}", f"SUMMARY:{uid}"]
    return "\r\n".join(lines + list(extra) + ["END:VEVENT", ""])


def vcal(*events):
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def assert_contract(test, data):
    """The hub's calendar.upcoming/1 rules (BlackDiamondHub broker/contracts)."""
    from bdh_sdk import contracts

    contracts.encode("calendar.upcoming/1", data)  # strict schema + 1 MB cap
    gen = data["generated"]
    test.assertIn("T", gen)
    datetime.fromisoformat(gen[:-1] + "+00:00" if gen.endswith("Z") else gen)
    for e in data["events"]:
        test.assertEqual(set(e), {"id", "occurrence", "title", "start", "end", "all_day", "location"})
        test.assertTrue(1 <= len(e["id"]) <= 300 and len(e["occurrence"]) <= 40)
        test.assertTrue(UTC_RE.match(e["start"]) and UTC_RE.match(e["end"]), e)
        test.assertLessEqual(e["start"], e["end"])


class _Base(TestCase):
    def setUp(self):
        cal._parsed.clear()
        sharing._last_stamp = ("", "")

    def feed(self, ics, **kw):
        kw.setdefault("share_with_apps", True)
        return Feed.objects.create(name=kw.pop("name", "Stefan"), url="https://x/ics", ics=ics,
                                   fetched_at=timezone.now(), **kw)

    def snap(self, now=NOW):
        data = sharing.snapshot(now)
        assert_contract(self, data)
        return data

    def rows(self, now=NOW):
        return self.snap(now)["events"]


@override_settings(HUB_LOCATION=TZ)
class SnapshotTests(_Base):
    def test_payload_matches_the_contract(self):
        flight = NOW + timedelta(days=15)
        f = self.feed(vcal(vevent("AS2152@google.com", flight, flight + timedelta(minutes=83),
                                  "LOCATION:Pullman/Moscow Regional Airport",
                                  "DESCRIPTION:Confirmation ABC123", "ATTENDEE:mailto:a@b.c")))
        Event.objects.create(title="Dinner", start=NOW + timedelta(days=1), end=NOW + timedelta(days=1, hours=2),
                             location="Masa's", notes="private")
        data = self.snap()
        self.assertEqual(data["generated"], "2026-12-03T17:00:00Z")
        self.assertEqual(data["events"], [
            {"id": f"local:{Event.objects.get().pk}", "occurrence": "", "title": "Dinner",
             "start": "2026-12-04T17:00:00Z", "end": "2026-12-04T19:00:00Z", "all_day": False,
             "location": "Masa's"},
            {"id": f"f{f.pk}:AS2152@google.com", "occurrence": "", "title": "AS2152@google.com",
             "start": "2026-12-18T17:00:00Z", "end": "2026-12-18T18:23:00Z", "all_day": False,
             "location": "Pullman/Moscow Regional Airport"},
        ])
        self.assertNotIn("ABC123", json.dumps(data))

    def test_long_text_is_cut_to_the_contract(self):
        Event.objects.create(title="T" * 200, location="L" * 200, start=NOW, end=NOW + timedelta(hours=1))
        self.feed(vcal(vevent("x" * 400, NOW, None, "LOCATION:" + "y" * 300)))
        rows = self.rows()
        self.assertTrue(all(len(r["title"]) <= 200 and len(r["location"]) <= 200 for r in rows))
        self.assertTrue(all(len(r["id"]) <= 300 for r in rows))

    def test_all_day_events_carry_their_dates(self):
        self.feed(vcal("BEGIN:VEVENT\r\nUID:ski@x\r\nDTSTART;VALUE=DATE:20261210\r\n"
                       "DTEND;VALUE=DATE:20261212\r\nSUMMARY:Ski trip\r\nEND:VEVENT\r\n"))
        [row] = self.rows()
        self.assertEqual((row["start"], row["end"], row["all_day"], row["occurrence"]),
                         ("2026-12-10T00:00:00Z", "2026-12-12T00:00:00Z", True, ""))

    def test_ids_stable_across_refetch_and_time_changes(self):
        start = NOW + timedelta(days=3)
        f = self.feed(vcal(vevent("trip@x", start)))
        before = self.rows()
        # A refetch: same events, new DTSTAMP, new parse.
        f.ics = vcal(vevent("trip@x", start)).replace(stamp(NOW), stamp(NOW + timedelta(hours=1)))
        f.fetched_at = timezone.now() + timedelta(minutes=1)
        f.save()
        self.assertEqual(self.rows(), before)
        # The event moves: same id and occurrence, new times.
        f.ics = vcal(vevent("trip@x", start + timedelta(hours=5)))
        f.fetched_at += timedelta(minutes=1)
        f.save()
        [after] = self.rows()
        self.assertEqual((after["id"], after["occurrence"]), (before[0]["id"], before[0]["occurrence"]))
        self.assertEqual(after["start"], "2026-12-06T22:00:00Z")

    def test_hub_event_keeps_its_id_when_edited(self):
        user = get_user_model().objects.create_user("admin", password="x", is_staff=True)
        self.client.force_login(user)
        ev = Event.objects.create(title="Lunch", start=NOW + timedelta(days=2), end=NOW + timedelta(days=2, hours=1))
        [before] = self.rows()
        with patch.object(cal, "kick_refresh", return_value=False):
            r = self.client.post(reverse("hub_calendar_api_event", args=[ev.pk]), json.dumps(
                {"title": "Lunch", "start": "2026-12-05T14:00", "end": "2026-12-05T15:00"}),
                content_type="application/json")
        self.assertEqual(r.status_code, 200)
        [after] = self.rows()
        self.assertEqual((after["id"], after["occurrence"]), (f"local:{ev.pk}", ""))
        self.assertNotEqual(after["start"], before["start"])
        self.assertEqual(after["start"], "2026-12-05T19:00:00Z")

    def test_recurring_feed_occurrences(self):
        first = datetime(2026, 12, 1, 23, 0, tzinfo=dt_timezone.utc)
        moved_from = first + timedelta(days=14)
        self.feed(vcal(
            vevent("practice@x", first, None, "RRULE:FREQ=WEEKLY;COUNT=4"),
            vevent("practice@x", moved_from + timedelta(hours=2), None, f"RECURRENCE-ID:{stamp(moved_from)}"),
            vevent("single@x", NOW + timedelta(days=4)),
        ))
        rows = [r for r in self.rows() if r["id"].endswith("practice@x")]
        # Dec 1 ended more than a day before NOW; Dec 15 moved by two hours.
        self.assertEqual([(r["occurrence"], r["start"]) for r in rows], [
            ("2026-12-08T23:00:00Z", "2026-12-08T23:00:00Z"),
            ("2026-12-15T23:00:00Z", "2026-12-16T01:00:00Z"),
            ("2026-12-22T23:00:00Z", "2026-12-22T23:00:00Z"),
        ])
        self.assertEqual(len({r["id"] for r in rows}), 1)
        single = next(r for r in self.rows() if r["id"].endswith("single@x"))
        self.assertEqual(single["occurrence"], "")

    def test_recurring_hub_event_occurrences(self):
        ev = Event.objects.create(title="Yoga", repeat="weekly", start=NOW + timedelta(days=1),
                                  end=NOW + timedelta(days=1, hours=1),
                                  exdates=[cal.iso(cal.to_local(NOW + timedelta(days=8)))])
        rows = self.rows()
        self.assertEqual({r["id"] for r in rows}, {f"local:{ev.pk}"})
        self.assertEqual([r["occurrence"] for r in rows], [
            "2026-12-04T17:00:00Z", "2026-12-18T17:00:00Z", "2026-12-25T17:00:00Z", "2027-01-01T17:00:00Z"])
        self.assertEqual([r["occurrence"] for r in rows], [r["start"] for r in rows])

    def test_feed_not_shared_unless_switched_on(self):
        self.feed(vcal(vevent("a@x", NOW + timedelta(days=1))), share_with_apps=False)
        self.assertEqual(self.rows(), [])

    def test_guest_app_and_hidden_events_are_never_shared(self):
        soon = NOW + timedelta(days=2)
        Event.objects.create(title="Guest hike", start=soon, end=soon + timedelta(hours=2),
                             stay_key="abc", expires_at=NOW + timedelta(days=5))
        self.feed(vcal(vevent("hidden@x", soon)), enabled=False)
        self.feed(vcal(vevent("sunpeaks@x", soon)), source="app", provider="events", share_name="events")
        self.feed(vcal(vevent("shared@x", soon)))
        self.assertEqual([r["title"] for r in self.rows()], ["shared@x"])

    def test_window_is_a_day_back_to_thirty_days_ahead(self):
        lo, hi = NOW - timedelta(days=1), NOW + timedelta(days=30)
        self.feed(vcal(
            vevent("ended-before@x", lo - timedelta(hours=2), lo - timedelta(minutes=1)),
            vevent("ends-inside@x", lo - timedelta(hours=1), lo + timedelta(minutes=30)),
            vevent("last@x", hi - timedelta(hours=1)),
            vevent("too-late@x", hi + timedelta(minutes=1)),
        ))
        self.assertEqual([r["title"] for r in self.rows()], ["ends-inside@x", "last@x"])

    def test_at_most_2000_events_earliest_first(self):
        Event.objects.bulk_create([
            Event(title=f"e{i}", start=NOW + timedelta(minutes=10 * i), end=NOW + timedelta(minutes=10 * i + 5))
            for i in range(2050)])
        with self.assertLogs("hub_calendar.sharing", "INFO"):
            rows = self.rows()
        self.assertEqual(len(rows), 2000)
        self.assertEqual((rows[0]["title"], rows[-1]["title"]), ("e0", "e1999"))

    def test_generated_only_moves_when_events_change(self):
        Event.objects.create(title="A", start=NOW + timedelta(days=1), end=NOW + timedelta(days=1, hours=1))
        first = self.snap()
        self.assertEqual(self.snap(NOW + timedelta(minutes=5)), first)
        Event.objects.create(title="B", start=NOW + timedelta(days=2), end=NOW + timedelta(days=2, hours=1))
        self.assertEqual(self.snap(NOW + timedelta(minutes=10))["generated"], "2026-12-03T17:10:00Z")


@override_settings(HUB_LOCATION=TZ)
class PublishTests(_Base):
    """Publishing through a fake hub broker."""

    def setUp(self):
        super().setUp()
        from bdh_sdk import contracts, settings, storage
        from bdh_sdk.testing import FakeBroker

        from hub_calendar.plugin import spec

        saved = (settings._store, storage._backend)

        def restore():
            settings.set_store(saved[0])
            storage.set_state_backend(saved[1])
        contracts._reset()
        self.addCleanup(contracts._reset)
        self.broker = FakeBroker.for_plugin(spec, install=True)
        self.broker.set_manifest_shares("hub_calendar", spec.shares)
        self.broker.start()
        self.addCleanup(restore)
        self.addCleanup(self.broker.stop)
        now = patch("django.utils.timezone.now", return_value=NOW)
        now.start()
        self.addCleanup(now.stop)
        self.admin = get_user_model().objects.create_user("admin", password="x", is_staff=True)

    def published(self):
        revs = self.broker.share_revisions.get(("hub_calendar", "calendar-upcoming")) or []
        out = []
        for rev in revs:
            data = json.loads(self.broker.share_blobs[("hub_calendar", rev["main"])]["data"])
            assert_contract(self, data)
            out.append(data)
        return out

    def no_rate_limit(self):
        from bdh_sdk import contracts
        self.broker.contract_publish_interval = 0
        p = patch.object(contracts, "MIN_INTERVAL", 0)
        p.start()
        self.addCleanup(p.stop)

    def test_manifest_declares_the_contract_share(self):
        from hub_calendar.plugin import spec
        self.assertIn({"name": "calendar-upcoming", "contract": "calendar.upcoming/1",
                       "type": "application/json", "title": "Upcoming events"}, list(spec.shares))

    def test_unchanged_snapshot_is_published_once(self):
        Event.objects.create(title="A", start=NOW + timedelta(days=1), end=NOW + timedelta(days=1, hours=1))
        self.assertEqual(sharing.publish_upcoming("test"), 1)
        self.assertIsNone(sharing.publish_upcoming("test"))
        self.assertEqual(len(self.broker.ops("shares.publish")), 1)
        self.assertEqual([e["title"] for e in self.published()[-1]["events"]], ["A"])

    def test_changes_inside_the_rate_limit_are_coalesced(self):
        from bdh_sdk import contracts
        self.assertEqual(sharing.publish_upcoming("test"), 1)
        Event.objects.create(title="A", start=NOW + timedelta(days=1), end=NOW + timedelta(days=1, hours=1))
        self.assertIsNone(sharing.publish_upcoming("test"))
        self.assertEqual(len(self.broker.ops("shares.publish")), 1)
        pending = contracts._pending[("calendar.upcoming/1", "calendar-upcoming")]
        self.assertEqual([e["title"] for e in json.loads(pending)["events"]], ["A"])

    def test_hub_refusal_is_logged_not_raised(self):
        self.broker.set_manifest_shares("hub_calendar", [])
        with self.assertLogs("hub_calendar.sharing", "WARNING"):
            self.assertIsNone(sharing.publish_upcoming("test"))

    def test_without_a_broker_nothing_happens(self):
        with patch.object(sharing, "_broker", return_value=False), \
                patch("bdh_sdk.contracts.publish") as publish:
            self.assertIsNone(sharing.publish_upcoming("test"))
        publish.assert_not_called()

    def test_event_add_edit_and_delete_publish(self):
        self.no_rate_limit()
        self.client.force_login(self.admin)
        with patch.object(cal, "kick_refresh", return_value=False):
            r = self.client.post(reverse("hub_calendar_api_events"), json.dumps(
                {"title": "Ski", "start": "2026-12-05T09:00", "end": "2026-12-05T12:00"}),
                content_type="application/json")
            pk = r.json()["id"]
            self.assertEqual([e["id"] for e in self.published()[-1]["events"]], [f"local:{pk}"])
            self.client.post(reverse("hub_calendar_api_event", args=[pk]), json.dumps(
                {"title": "Ski lesson", "start": "2026-12-05T09:00", "end": "2026-12-05T12:00"}),
                content_type="application/json")
            self.assertEqual(self.published()[-1]["events"][0]["title"], "Ski lesson")
            self.client.post(reverse("hub_calendar_api_event_delete", args=[pk]), "{}",
                             content_type="application/json")
        self.assertEqual(self.published()[-1]["events"], [])

    def test_guest_events_publish_nothing_new(self):
        self.client.force_login(self.admin)
        self.assertEqual(sharing.publish_upcoming("test"), 1)
        Event.objects.create(title="Guest", start=NOW + timedelta(days=1), end=NOW + timedelta(days=1, hours=1),
                             stay_key="abc", expires_at=NOW + timedelta(days=3))
        self.assertIsNone(sharing.publish_upcoming("test"))
        self.assertEqual(len(self.broker.ops("shares.publish")), 1)

    def test_share_switch_in_feed_settings(self):
        self.no_rate_limit()
        self.client.force_login(self.admin)
        f = self.feed(vcal(vevent("g@x", NOW + timedelta(days=2))), share_with_apps=False)
        r = self.client.get(reverse("hub_calendar_feeds"))
        self.assertContains(r, 'name="share_with_apps"')
        post = {"action": "save", "id": f.pk, "name": "Stefan", "url": f.url, "enabled": "on"}
        self.client.post(reverse("hub_calendar_feeds"), {**post, "share_with_apps": "on"})
        f.refresh_from_db()
        self.assertTrue(f.share_with_apps)
        self.assertEqual([e["id"] for e in self.published()[-1]["events"]], [f"f{f.pk}:g@x"])
        self.client.post(reverse("hub_calendar_feeds"), post)
        f.refresh_from_db()
        self.assertFalse(f.share_with_apps)
        self.assertEqual(self.published()[-1]["events"], [])

    def test_app_feeds_cannot_be_switched_on(self):
        self.client.force_login(self.admin)
        f = self.feed(vcal(vevent("sp@x", NOW + timedelta(days=2))), share_with_apps=False,
                      source="app", provider="events", share_name="events")
        r = self.client.get(reverse("hub_calendar_feeds"))
        self.assertNotContains(r, 'name="share_with_apps"')
        self.client.post(reverse("hub_calendar_feeds"), {"action": "save", "id": f.pk, "name": "Sun Peaks",
                                                         "enabled": "on", "share_with_apps": "on"})
        f.refresh_from_db()
        self.assertFalse(f.share_with_apps)

    def test_feed_refresh_publishes(self):
        f = self.feed("", share_with_apps=True)
        Feed.objects.filter(pk=f.pk).update(last_attempt=None)
        cache_lock = patch.object(cal.cache, "delete")
        with patch.object(cal, "fetch_ics", return_value=vcal(vevent("new@x", NOW + timedelta(days=1)))), \
                patch.object(cal, "close_old_connections"), cache_lock:
            cal._refresh_worker([f.pk])
        self.assertEqual([e["id"] for e in self.published()[-1]["events"]], [f"f{f.pk}:new@x"])

    def test_wake_publishes_in_the_background(self):
        with patch.object(sharing, "publish_upcoming") as publish, \
                patch.object(sharing, "close_old_connections"):
            self.assertTrue(sharing.publish_soon("wake"))
            for t in threading.enumerate():
                if t.name == "hub-calendar-share":
                    t.join(5)
        publish.assert_called_once_with("wake")

    def test_status_hook_asks_for_a_publish(self):
        from hub_calendar import homepage
        with patch.object(sharing, "publish_soon") as soon, patch.object(cal, "kick_refresh", return_value=False):
            homepage.status()
        soon.assert_called_once_with("wake")

    def test_start_publishes_after_a_delay_behind_a_broker(self):
        with patch.dict("os.environ", {"BDH_BROKER_URL": "http://broker"}), \
                patch.object(sharing, "publish_soon") as soon:
            sharing.publish_on_start()
        soon.assert_called_once_with("start", delay=sharing.START_DELAY)
        with patch.dict("os.environ", {"BDH_BROKER_URL": ""}), patch.object(sharing, "publish_soon") as soon:
            sharing.publish_on_start()
        soon.assert_not_called()
