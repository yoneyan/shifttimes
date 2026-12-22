import csv
from datetime import date, time, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from custom_auth.models import Group, UserGroup
from shift import overtime
from shift.models import AttendanceRecord, AttendanceSetting, FeatureSetting, ShiftAssignment, TimeSlot

# 2026-03-01 は日曜日
MONTH_FROM = date(2026, 3, 1)
MONTH_TO = date(2026, 3, 31)


def record(day, start, end, break_minutes=0, user_id=1):
    return AttendanceRecord(user_id=user_id, work_date=day, start_time=start, end_time=end, break_minutes=break_minutes)


class OvertimeCalculationTests(SimpleTestCase):
    """残業・深夜の計算"""

    def _overtime(self, records, month_from=MONTH_FROM, month_to=MONTH_TO):
        return overtime.summarize(records, month_from, month_to)[1].overtime_minutes

    def test_night_minutes(self):
        cases = (
            (time(9), time(17), 0, 0),
            (time(18), time(22), 0, 0),
            (time(20), time(23, 30), 0, 90),
            (time(22), time(6), 60, 420),
            (time(4), time(8), 0, 60),
            (time(23), time(1), 0, 120),
            # 深夜だけの勤務では、実働時間を超えて数えない
            (time(22), time(5), 60, 360),
            (time(5), time(4), 0, 360),
            (time(9), None, 0, 0),
        )
        for start, end, break_minutes, expected in cases:
            with self.subTest(start=start, end=end):
                self.assertEqual(overtime.night_minutes(record(MONTH_FROM, start, end, break_minutes)), expected)

    def test_night_minutes_until_next_night(self):
        # 23:00 出勤、翌 22:30 退勤。翌日の 22:00 以降も深夜に数える
        self.assertEqual(overtime.night_minutes(record(MONTH_FROM, time(23), time(22, 30))), 6 * 60 + 30)

    def test_daily_limit_uses_the_total_of_the_day(self):
        day = date(2026, 3, 2)
        self.assertEqual(self._overtime([record(day, time(9), time(18), 60)]), 0)
        self.assertEqual(self._overtime([record(day, time(8), time(13)), record(day, time(14), time(19))]), 120)

    def test_weekly_limit_does_not_count_daily_overtime_twice(self):
        # 月〜土に 9 時間ずつ: 1 日の超過 1 時間 × 6 日 + 6 日目の 8 時間が週 40 時間を超える
        records = [record(date(2026, 3, 2) + timedelta(days=i), time(9), time(18)) for i in range(6)]
        self.assertEqual(self._overtime(records), 6 * 60 + 8 * 60)

    def test_week_starts_on_sunday(self):
        # 水〜土の 4 日と、次の日曜〜火曜の 3 日。どちらの週も 40 時間を超えない
        records = [record(date(2026, 3, 4) + timedelta(days=i), time(9), time(17)) for i in range(7)]
        self.assertEqual(self._overtime(records), 0)

    def test_week_crossing_months_counts_each_day_in_its_own_month(self):
        # 3/29（日）〜4/3（金）に 8 時間ずつ。40 時間を超えるのは 4/3 のぶんだけ
        records = [record(date(2026, 3, 29) + timedelta(days=i), time(9), time(17)) for i in range(6)]
        self.assertEqual(self._overtime(records), 0)
        self.assertEqual(self._overtime(records, date(2026, 4, 1), date(2026, 4, 30)), 480)


class OvertimeViewTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.admin_user, self.member = (
            user_model.objects.create(username=name, username_jp=name, email=f"{name}@example.com", is_active=True)
            for name in ("admin", "member")
        )
        self.group = Group.objects.create(name="shop", name_jp="店舗")
        UserGroup.objects.create(user=self.admin_user, group=self.group, is_admin=True)
        UserGroup.objects.create(user=self.member, group=self.group)
        AttendanceSetting.objects.create(group=self.group, is_enabled=True)
        self.features = FeatureSetting.objects.create(group=self.group, overtime_enabled=True)
        for day in (date(2026, 3, 2), date(2026, 3, 3)):
            AttendanceRecord.objects.create(
                group=self.group, user=self.member, work_date=day, start_time=time(14), end_time=time(23)
            )

    def _get(self, name, user=None, **params):
        self.client.force_login(user or self.admin_user)
        return self.client.get(reverse(name, args=[self.group.id]), {"month": "2026-03", **params})

    def _csv(self, kind):
        content = self._get("shift:attendance_summary_csv", kind=kind).content.decode()
        return list(csv.DictReader(content.lstrip("\ufeff").splitlines()))

    def test_summary_and_csv_show_totals(self):
        response = self._get("shift:attendance_summary")
        row = next(row for row in response.context["member_rows"] if row["member"] == self.member)
        self.assertEqual((row["overtime"].overtime_display, row["overtime"].night_display), ("2:00", "2:00"))
        self.assertContains(response, "残業")

        members = {row["ユーザー名"]: row for row in self._csv("members")}
        self.assertEqual((members["member"]["残業（分）"], members["member"]["深夜（分）"]), ("120", "120"))
        self.assertEqual(members["admin"]["残業（分）"], "0")
        self.assertEqual(self._csv("records")[0]["深夜（分）"], "60")
        self.assertContains(self._get("shift:attendance", self.member), "残業 2:00")

    def test_columns_do_not_depend_on_having_members(self):
        with mock.patch("shift.attendance_views._summary_members", return_value=[]):
            self.assertTrue(self._get("shift:attendance_summary").context["overtime_enabled"])
            header = self._get("shift:attendance_summary_csv", kind="members").content.decode()

        self.assertIn("残業（分）", header)
        self.assertIn("深夜（分）", header)

    def test_nothing_is_shown_when_disabled(self):
        self.features.overtime_enabled = False
        self.features.save()

        self.assertNotContains(self._get("shift:attendance_summary"), "残業")
        self.assertNotContains(self._get("shift:attendance", self.member), "残業")
        self.assertNotIn("残業（分）", self._csv("members")[0])
        self.assertNotIn("深夜（分）", self._csv("records")[0])

    def test_compare_shows_planned_and_actual_time(self):
        self.features.assignment_enabled = self.features.compare_enabled = True
        self.features.save()
        slot = TimeSlot.objects.create(group=self.group, name="遅番", start_time=time(14), end_time=time(22, 30))
        ShiftAssignment.objects.create(
            group=self.group, user=self.member, work_date=date(2026, 3, 2), time_slot=slot, is_published=True
        )

        row = self._get("shift:assignment_compare").context["member_rows"][0]

        self.assertEqual(
            (row["planned_display"], row["actual_display"], row["difference_display"]), ("8:30", "18:00", "+9:30")
        )
