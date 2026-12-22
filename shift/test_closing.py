from datetime import datetime, time, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from custom_auth.account_deletion import erase_user
from custom_auth.models import Group, UserGroup
from shift import closing
from shift.models import (
    AttendanceApproval,
    AttendanceClosing,
    AttendanceRecord,
    AttendanceSetting,
    WorkType,
)


class AttendanceClosingTests(TestCase):
    """勤怠の提出・承認・月締め"""

    def setUp(self):
        user_model = get_user_model()
        self.admin_user, self.member, self.other = (
            user_model.objects.create(username=name, username_jp=name, email=f"{name}@example.com", is_active=True)
            for name in ("admin", "member", "other")
        )
        self.group = Group.objects.create(name="shop", name_jp="店舗")
        UserGroup.objects.create(user=self.admin_user, group=self.group, is_admin=True)
        UserGroup.objects.create(user=self.member, group=self.group)
        UserGroup.objects.create(user=self.other, group=self.group)
        AttendanceSetting.objects.create(
            group=self.group, is_enabled=True, allow_manual_input=True, allow_clock_button=True
        )
        self.today = timezone.now().date()
        # 締められるのは終わった月だけなので、前月を使う
        self.day = self.today.replace(day=1) - timedelta(days=1)
        self.month = self.day.replace(day=1)
        self.month_value = self.month.strftime("%Y-%m")
        self.record = self._record(self.member, self.day)
        self.closing_url = reverse("shift:attendance_closing", args=[self.group.id])
        self.attendance_url = reverse("shift:attendance", args=[self.group.id])

    def _record(self, user, day, start=time(9), end=time(17), **kwargs):
        return AttendanceRecord.objects.create(
            group=self.group, user=user, work_date=day, start_time=start, end_time=end, **kwargs
        )

    def _submit(self, user=None, action="submit", month=None):
        self.client.force_login(user or self.member)
        return self.client.post(
            reverse("shift:attendance_submit", args=[self.group.id]),
            {"month": month or self.month_value, "action": action},
        )

    def _version(self, user):
        return closing.content_version(
            list(AttendanceRecord.objects.filter(user=user, work_date__gte=self.month, work_date__lte=self.day))
        )

    def _admin(self, action, user=None, **extra):
        self.client.force_login(self.admin_user)
        data = {"month": self.month_value, "action": action, **extra}
        if user:
            data.update({"user_id": user.id, "version": extra.get("version", self._version(user))})
        return self.client.post(self.closing_url, data)

    def _status(self, user=None):
        approval = AttendanceApproval.objects.filter(user=user or self.member).first()
        return approval.status if approval else None

    def _edit(self, actor, start="10:00"):
        self.client.force_login(actor)
        data = {
            "month": self.month_value,
            "record_id": self.record.id,
            "action": "save",
            "start_time": start,
            "end_time": "17:00",
        }
        url = self.attendance_url
        if actor == self.admin_user:
            url = reverse("shift:attendance_summary", args=[self.group.id])
            data["user_id"] = self.member.id
        self.client.post(url, data)
        self.record.refresh_from_db()
        return self.record.start_time

    def test_submitted_month_is_locked_for_member_but_not_for_admin(self):
        self._submit()

        self.assertEqual(self._status(), AttendanceApproval.SUBMITTED)
        self.assertEqual(self._edit(self.member), time(9))
        self.assertEqual(self._edit(self.admin_user), time(10))

        self._submit(action="withdraw")
        self.assertIsNone(self._status())
        self.assertEqual(self._edit(self.member, "11:00"), time(11))

    def test_member_cannot_add_or_delete_in_submitted_month(self):
        self._submit()
        self.client.post(
            self.attendance_url,
            {"month": self.month_value, "work_date": self.month.isoformat(), "start_time": "09:00"},
        )
        self.client.post(
            self.attendance_url, {"month": self.month_value, "record_id": self.record.id, "action": "delete"}
        )

        self.assertEqual(AttendanceRecord.objects.get(), self.record)
        self.assertNotContains(
            self.client.get(self.attendance_url, {"month": self.month_value}), 'data-attendance-action="edit"'
        )

    def test_approved_month_is_locked_until_sent_back(self):
        self._submit()
        self._admin("approve", self.member)

        self.assertEqual(self._status(), AttendanceApproval.APPROVED)
        self.assertEqual(self._edit(self.admin_user), time(9))
        self._submit(action="withdraw")
        self.assertEqual(self._status(), AttendanceApproval.APPROVED)

        self._admin("return", self.member, note="休憩が抜けています")
        self.assertEqual(self._status(), AttendanceApproval.RETURNED)
        self.assertEqual(self._edit(self.member), time(10))
        self.assertEqual([m.to for m in mail.outbox], [["member@example.com"]] * 2)
        self.assertIn("休憩が抜けています", mail.outbox[1].body)
        page = self.client.get(self.attendance_url, {"month": self.month_value})
        self.assertContains(page, "休憩が抜けています")

    def test_former_member_is_notified_without_a_link(self):
        self._admin("approve", self.member)
        UserGroup.objects.filter(user=self.member).delete()
        self._admin("return", self.member)

        self.assertEqual([self.attendance_url in message.body for message in mail.outbox], [True, False])

    def test_incomplete_records_cannot_be_submitted_or_approved(self):
        self._record(self.member, self.month, start=time(9), end=None)

        self._submit()
        self._admin("approve", self.member)

        self.assertIsNone(self._status())

    def test_empty_or_future_month_cannot_be_submitted(self):
        self._submit(self.other)
        future = (self.today.replace(day=1) + timedelta(days=40)).replace(day=5)
        self._record(self.member, future)
        self._submit(month=future.strftime("%Y-%m"))

        self.assertFalse(AttendanceApproval.objects.exists())

    def test_approval_is_rejected_when_content_changed(self):
        version = self._version(self.member)
        self._record(self.member, self.month)

        self._admin("approve", self.member, version=version)

        self.assertIsNone(self._status())

    def test_approve_all_only_approves_submitted(self):
        self._record(self.other, self.day)
        self._submit()

        versions = {"version_%d" % user.id: self._version(user) for user in (self.member, self.other)}
        self._admin("approve_all", **versions)

        self.assertEqual(self._status(self.member), AttendanceApproval.APPROVED)
        self.assertIsNone(self._status(self.other))

    def test_submitted_count_ignores_people_who_are_no_longer_listed(self):
        self._submit()
        self._submit(self.other)  # 勤怠がないので提出されない
        self.client.force_login(self.admin_user)
        self.assertEqual(self.client.get(self.closing_url, {"month": self.month_value}).context["submitted_count"], 1)

        UserGroup.objects.filter(user=self.member).delete()
        AttendanceRecord.objects.filter(user=self.member).delete()
        self.assertEqual(self.client.get(self.closing_url, {"month": self.month_value}).context["submitted_count"], 0)

    def test_erasing_an_admin_clears_the_id_but_keeps_the_history(self):
        self._submit()
        self._admin("approve", self.member)
        self._admin("close")
        admin_id = self.admin_user.id
        erase_user(self.admin_user)

        for history, name in (
            (AttendanceApproval.history, "reviewed_by"),
            (AttendanceClosing.history, "closed_by"),
        ):
            self.assertTrue(history.exists())
            self.assertFalse(history.filter(**{"%s_id" % name: admin_id}).exists())

    def test_close_requires_all_approved_and_locks_everyone(self):
        self._record(self.other, self.day)
        self._admin("approve", self.member)
        self._admin("close")
        self.assertFalse(AttendanceClosing.objects.exists())

        self._admin("approve", self.other)
        self._admin("close")
        self.assertEqual(AttendanceClosing.objects.get().closed_by, self.admin_user)
        self.assertEqual(self._edit(self.admin_user), time(9))
        # 勤怠がなかった人も、締めた月には追加できない
        self.client.force_login(self.admin_user)
        self.client.post(
            self.attendance_url,
            {"month": self.month_value, "work_date": self.day.isoformat(), "start_time": "09:00"},
        )
        self.assertEqual(AttendanceRecord.objects.count(), 2)
        self._admin("return", self.member)
        self.assertEqual(self._status(), AttendanceApproval.APPROVED)

        self._admin("reopen")
        self.assertFalse(AttendanceClosing.objects.exists())

    def test_current_month_cannot_be_closed(self):
        self._admin("close", month=self.today.strftime("%Y-%m"))

        self.assertFalse(AttendanceClosing.objects.exists())

    def test_clock_is_blocked_in_locked_month(self):
        self.client.force_login(self.member)
        AttendanceClosing.objects.create(group=self.group, month=self.today.replace(day=1))

        response = self.client.post(reverse("shift:attendance_clock", args=[self.group.id]), {"action": "in"})

        self.assertIn("締められている", str(list(get_messages(response.wsgi_request))[0]))
        self.assertFalse(AttendanceRecord.objects.filter(work_date=self.today).exists())

    def test_clock_out_of_overnight_shift_checks_the_month_it_started(self):
        self.record.delete()
        record = self._record(self.member, self.day, start=time(22), end=None)
        AttendanceClosing.objects.create(group=self.group, month=self.month)
        self.client.force_login(self.member)

        first_day = self.day + timedelta(days=1)
        with mock.patch("django.utils.timezone.now", return_value=datetime.combine(first_day, time(6))):
            self.client.post(reverse("shift:attendance_clock", args=[self.group.id]), {"action": "out"})

        record.refresh_from_db()
        self.assertIsNone(record.end_time)

    def test_hourly_rate_change_skips_approved_and_closed_records(self):
        work_type = WorkType.objects.create(group=self.group, name="レジ", hourly_rate=1000)
        AttendanceRecord.objects.update(work_type=work_type, hourly_rate=1000)
        current = self._record(self.member, self.today, work_type=work_type, hourly_rate=1000)
        AttendanceApproval.objects.create(
            group=self.group, user=self.member, month=self.month, status=AttendanceApproval.APPROVED
        )
        self.client.force_login(self.admin_user)

        self.client.post(
            reverse("shift:attendance_settings", args=[self.group.id]),
            {
                "action": "work_type",
                "work_type_id": work_type.id,
                "name": "レジ",
                "hourly_rate": 1200,
                "is_active": "on",
                "display_order": 0,
                "apply_from": self.month.isoformat(),
            },
        )

        self.record.refresh_from_db()
        current.refresh_from_db()
        self.assertEqual((self.record.hourly_rate, current.hourly_rate), (1000, 1200))

    def test_only_group_admin_can_open_closing_page(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.closing_url).status_code, 403)
        self.assertEqual(self.client.post(self.closing_url, {"action": "close"}).status_code, 403)

        self.client.force_login(self.admin_user)
        response = self.client.get(self.closing_url, {"month": self.month_value})
        self.assertContains(response, "未提出")
        with self.assertRaises(closing.ClosingError):
            closing.reopen(self.group, self.month, self.member)
