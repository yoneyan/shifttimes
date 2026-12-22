from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from custom_auth.account_deletion import erase_user
from custom_auth.models import Group, UserGroup
from shift import ical
from shift.models import CalendarFeed, FeatureSetting, ShiftAssignment, TimeSlot


class CalendarFeedTests(TestCase):
    """確定シフトの iCal 配信"""

    def setUp(self):
        user_model = get_user_model()
        self.member, self.other = (
            user_model.objects.create(username=name, username_jp=name, email=f"{name}@example.com", is_active=True)
            for name in ("member", "other")
        )
        self.group, self.slot = self._group("shop", "店舗")
        self.day = timezone.now().date() + timedelta(days=3)
        self.settings_url = reverse("shift:calendar_settings")

    def _group(self, name, name_jp, **features):
        group = Group.objects.create(name=name, name_jp=name_jp)
        for user in (self.member, self.other):
            UserGroup.objects.create(user=user, group=group)
        FeatureSetting.objects.create(group=group, **{"assignment_enabled": True, "ical_enabled": True, **features})
        return group, TimeSlot.objects.create(group=group, name="早番", start_time=time(9), end_time=time(13))

    def _assign(self, user=None, day=None, slot=None, published=True, note=""):
        slot = slot or self.slot
        return ShiftAssignment.objects.create(
            group=slot.group,
            user=user or self.member,
            work_date=day or self.day,
            time_slot=slot,
            is_published=published,
            note=note,
        )

    def _feed(self, token=None):
        self.client.logout()
        token = token or ical.issue(self.member).token
        return self.client.get(reverse("shift:calendar_feed", args=[token]))

    def _events(self, response):
        return response.content.decode().count("BEGIN:VEVENT")

    def test_feed_contains_own_published_shift_in_utc(self):
        assignment = self._assign(note="持ち物: 鍵, 名札;\n裏口から")
        self._assign(self.other)
        self._assign(day=self.day + timedelta(days=1), published=False)
        self._assign(day=self.day - timedelta(days=200))

        response = self._feed()

        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        self.assertEqual(self._events(response), 1)
        body = response.content.decode().replace("\r\n ", "")
        day = self.day.strftime("%Y%m%d")
        self.assertIn("UID:shift-%d@" % assignment.id, body)
        self.assertIn("DTSTART:%sT000000Z\r\nDTEND:%sT040000Z\r\n" % (day, day), body)
        self.assertIn("SUMMARY:店舗 早番\r\n", body)
        self.assertIn("DESCRIPTION:持ち物: 鍵\\, 名札\\;\\n裏口から\r\n", body)

    def test_long_lines_are_folded_without_breaking_characters(self):
        self._assign(note="あ" * 100)
        lines = self._feed().content.split(b"\r\n")

        self.assertLessEqual(max(len(line) for line in lines), 75)
        for line in lines:
            line.decode()

    def test_disabled_or_left_groups_are_excluded(self):
        _, disabled_slot = self._group("off", "無効", ical_enabled=False)
        _, no_assignment_slot = self._group("draft", "前提なし", assignment_enabled=False)
        left_group, left_slot = self._group("left", "脱退")
        UserGroup.objects.filter(group=left_group).delete()
        for slot in (self.slot, disabled_slot, no_assignment_slot, left_slot):
            self._assign(slot=slot)

        response = self._feed()

        self.assertEqual(self._events(response), 1)
        self.assertIn("店舗", response.content.decode())

    def test_reissue_and_stop_invalidate_the_url(self):
        self.client.force_login(self.member)
        self.client.post(self.settings_url, {"action": "issue"})
        first = CalendarFeed.objects.get().token
        self.assertContains(self.client.get(self.settings_url), first)
        self.client.post(self.settings_url, {"action": "issue"})
        second = CalendarFeed.objects.get().token
        self.assertEqual((self._feed(first).status_code, self._feed(second).status_code), (404, 200))

        self.client.force_login(self.member)
        self.client.post(self.settings_url, {"action": "stop"})
        self.assertEqual(self._feed(second).status_code, 404)

    def test_url_cannot_be_issued_without_an_enabled_group(self):
        FeatureSetting.objects.update(ical_enabled=False)
        self.client.force_login(self.member)
        self.client.post(self.settings_url, {"action": "issue"})

        self.assertFalse(CalendarFeed.objects.exists())

    def test_inactive_or_erased_user_has_no_feed(self):
        token = ical.issue(self.member).token
        self.member.is_active = False
        self.member.save()
        self.assertEqual(self._feed(token).status_code, 404)

        erase_user(self.member)
        self.assertFalse(CalendarFeed.objects.exists())

    def test_settings_require_login_and_link_follows_the_feature(self):
        self.assertEqual(self.client.get(self.settings_url).status_code, 302)

        page = reverse("shift:assignment_member", args=[self.group.id])
        self.client.force_login(self.member)
        self.assertContains(self.client.get(page), self.settings_url)
        FeatureSetting.objects.update(ical_enabled=False)
        self.assertNotContains(self.client.get(page), self.settings_url)

    @override_settings(SITE_URL="https://shift.example.com/")
    def test_urls_are_absolute(self):
        token = ical.issue(self.member).token
        self.client.force_login(self.member)
        response = self.client.get(self.settings_url)

        self.assertContains(response, "https://shift.example.com/shift/calendar/%s.ics" % token)
        self.assertContains(response, "webcal://shift.example.com/shift/calendar/%s.ics" % token)
