import http.client
import json
import smtplib
import urllib.error
from datetime import time, timedelta
from io import StringIO
from unittest import mock

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from custom_auth import line
from custom_auth.account_deletion import erase_user
from custom_auth.models import Group, LineAccount, NotificationPreference, UserGroup
from shift import personal_notify
from shift.models import FeatureSetting, ReminderDelivery, ShiftAssignment, ShiftDeadline, ShiftEntry, TimeSlot

LINE_SETTINGS = {
    "LINE_LOGIN_CHANNEL_ID": "1",
    "LINE_LOGIN_CHANNEL_SECRET": "s",
    "LINE_MESSAGING_CHANNEL_ACCESS_TOKEN": "messaging-token",
}


class PersonalNotifyTests(TestCase):
    """メール・LINE の個人通知"""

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
        FeatureSetting.objects.create(group=self.group, assignment_enabled=True)
        self.slot = TimeSlot.objects.create(group=self.group, name="早番", start_time=time(9), end_time=time(13))
        self.today = timezone.now().date()

    def _recipients(self):
        return sorted(address for message in mail.outbox for address in message.to)

    def _send(self, users=None):
        return personal_notify.send(users or [self.member, self.other], personal_notify.PUBLISHED, "件名", ["本文"])

    def _publish(self):
        self.client.force_login(self.admin_user)
        url = reverse("shift:assignment", args=[self.group.id])
        return self.client.post(url, {"month": self.today.strftime("%Y-%m"), "action": "publish"})

    def _assign(self, user):
        ShiftAssignment.objects.create(group=self.group, user=user, work_date=self.today, time_slot=self.slot)

    def test_publishing_notifies_only_members_on_the_shift(self):
        self._assign(self.member)
        # 外れた人の割り当てが残っていても知らせない
        self._assign(self.other)
        UserGroup.objects.filter(user=self.other).delete()

        self._publish()

        self.assertEqual(self._recipients(), ["member@example.com"])
        self.assertIn("shift", mail.outbox[0].body)

    def test_mail_does_not_reveal_other_addresses(self):
        self._send()

        self.assertEqual([message.recipients() for message in mail.outbox], [[self.member.email], [self.other.email]])

    def test_rejected_address_does_not_count_as_sent(self):
        def send_messages(messages):
            if messages[0].to == [self.member.email]:
                raise smtplib.SMTPRecipientsRefused({self.member.email: (450, b"try later")})
            return 1

        connection = mock.Mock(send_messages=mock.Mock(side_effect=send_messages))
        with (
            mock.patch("shift.personal_notify.mail.mailers", mock.Mock(default=connection)),
            self.assertLogs("shift.personal_notify", "ERROR"),
        ):
            result = self._send()

        self.assertEqual(result.failed, {(self.member.id, "email")})
        self.assertEqual(result.sent, {(self.other.id, "email")})
        connection.close.assert_called_once()

    def test_transport_failure_stops_sending(self):
        connection = mock.Mock(send_messages=mock.Mock(side_effect=TimeoutError))
        with (
            mock.patch("shift.personal_notify.mail.mailers", mock.Mock(default=connection)),
            self.assertLogs("shift.personal_notify", "ERROR"),
        ):
            result = self._send()

        connection.send_messages.assert_called_once()
        self.assertEqual(result.failed, {(self.member.id, "email"), (self.other.id, "email")})

    def test_result_is_discarded_when_dates_change_while_sending(self):
        deadline = ShiftDeadline.objects.create(
            group=self.group, period_start=self.today, period_end=self.today, deadline_date=self.today
        )
        self.client.force_login(self.admin_user)
        send = personal_notify.send

        def change_dates_then_send(*args, **kwargs):
            self.client.post(
                reverse("shift:schedule_settings", args=[self.group.id]),
                {
                    "action": "deadline",
                    "deadline_id": deadline.id,
                    "period_start": self.today,
                    "period_end": self.today,
                    "deadline_date": self.today + timedelta(days=1),
                    "note": "",
                },
            )
            return send(*args, **kwargs)

        with mock.patch("shift.personal_notify.send", side_effect=change_dates_then_send):
            self.assertFalse(personal_notify.notify_deadline_reminder(self.group, deadline, 0))

        current = ShiftDeadline.objects.get()
        self.assertIsNone(current.personal_reminder_sent_at)
        self.assertFalse(current.reminder_deliveries.exists())
        # 古い日付のまま読み込んでいた実行も送らない
        self.assertFalse(personal_notify.notify_deadline_reminder(self.group, deadline, 0))
        self.assertTrue(personal_notify.notify_deadline_reminder(self.group, current, 1))

    def test_member_erased_while_sending_does_not_lose_other_records(self):
        deadline = ShiftDeadline.objects.create(
            group=self.group, period_start=self.today, period_end=self.today, deadline_date=self.today
        )
        send = personal_notify.send

        def send_then_erase(*args, **kwargs):
            result = send(*args, **kwargs)
            erase_user(self.other)
            return result

        with mock.patch("shift.personal_notify.send", side_effect=send_then_erase):
            self.assertTrue(personal_notify.notify_deadline_reminder(self.group, deadline, 0))

        self.assertEqual(deadline.reminder_deliveries.count(), 2)

    def test_changing_dates_in_django_admin_resets_the_reminder(self):
        now = timezone.now()
        deadline = ShiftDeadline.objects.create(
            group=self.group,
            period_start=self.today,
            period_end=self.today,
            deadline_date=self.today,
            personal_reminder_sent_at=now,
        )
        ReminderDelivery.objects.create(deadline=deadline, user=self.member, channel="email")
        model_admin = admin.site._registry[ShiftDeadline]
        model_admin.save_model(mock.Mock(user=self.admin_user), deadline, mock.Mock(changed_data=["note"]), True)
        self.assertEqual(deadline.reminder_deliveries.count(), 1)

        model_admin.save_model(
            mock.Mock(user=self.admin_user), deadline, mock.Mock(changed_data=["deadline_date"]), True
        )
        deadline.refresh_from_db()
        self.assertIsNone(deadline.personal_reminder_sent_at)
        self.assertFalse(deadline.reminder_deliveries.exists())

    def test_overlapping_reminders_are_sent_once(self):
        deadline = ShiftDeadline.objects.create(
            group=self.group, period_start=self.today, period_end=self.today, deadline_date=self.today
        )
        send = personal_notify.send

        def send_while_another_run_starts(*args, **kwargs):
            self.assertFalse(personal_notify.notify_deadline_reminder(self.group, deadline, 0))
            return send(*args, **kwargs)

        with mock.patch("shift.personal_notify.send", side_effect=send_while_another_run_starts) as patched:
            self.assertTrue(personal_notify.notify_deadline_reminder(self.group, deadline, 0))

        patched.assert_called_once()
        deadline.refresh_from_db()
        self.assertIsNone(deadline.personal_reminder_claimed_at)

        # 途中で落ちた実行の印は、時間がたてば無視する
        for age, expected in ((timedelta(minutes=5), False), (timedelta(hours=2), True)):
            ShiftDeadline.objects.update(
                personal_reminder_sent_at=None, personal_reminder_claimed_at=timezone.now() - age
            )
            self.assertEqual(personal_notify.notify_deadline_reminder(self.group, deadline, 0), expected)

    def test_preferences_are_respected(self):
        NotificationPreference.objects.create(user=self.member, email_enabled=False)
        NotificationPreference.objects.create(user=self.other, notify_published=False)

        result = self._send()

        self.assertEqual((result.sent, result.failed, mail.outbox), (set(), set(), []))

    def test_send_failure_does_not_stop_publishing(self):
        self._assign(self.member)
        with (
            mock.patch("django.core.mail.backends.locmem.EmailBackend.send_messages", side_effect=OSError),
            self.assertLogs("shift.personal_notify", "ERROR"),
        ):
            self._publish()

        self.assertTrue(ShiftAssignment.objects.get().is_published)

    @override_settings(**LINE_SETTINGS)
    def test_line_is_sent_to_linked_users_in_one_request(self):
        for user in (self.member, self.other):
            LineAccount.objects.create(user=user, line_user_id="U-%s" % user.username)
        NotificationPreference.objects.create(user=self.other, line_enabled=False)

        with mock.patch("custom_auth.line.urllib.request.urlopen") as urlopen:
            self._send([self.admin_user, self.member, self.other])

        urlopen.assert_called_once()
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, line.MULTICAST_URL)
        self.assertEqual(request.get_header("Authorization"), "Bearer messaging-token")
        self.assertEqual(json.loads(request.data)["to"], ["U-member"])

    @override_settings(**LINE_SETTINGS)
    def test_line_failure_is_logged_and_mail_is_still_sent(self):
        LineAccount.objects.create(user=self.member, line_user_id="U-member")
        with (
            mock.patch("custom_auth.line.urllib.request.urlopen", side_effect=urllib.error.URLError("down")),
            self.assertLogs("custom_auth.line", "WARNING"),
        ):
            result = self._send([self.member])

        self.assertEqual(result.sent, {(self.member.id, "email")})
        self.assertEqual(result.failed, {(self.member.id, "line")})

        self.assertEqual(self._recipients(), ["member@example.com"])

    def test_line_is_not_used_without_token(self):
        LineAccount.objects.create(user=self.member, line_user_id="U-member")
        with mock.patch("custom_auth.line.urllib.request.urlopen") as urlopen:
            self._send([self.member])

        urlopen.assert_not_called()

    def _remind(self, **options):
        call_command("send_shift_reminders", stdout=StringIO(), stderr=StringIO(), **options)

    def test_reminder_goes_to_unsubmitted_members_once_without_slack(self):
        deadline = ShiftDeadline.objects.create(
            group=self.group,
            period_start=self.today + timedelta(days=10),
            period_end=self.today + timedelta(days=20),
            deadline_date=self.today + timedelta(days=1),
        )
        ShiftEntry.objects.create(
            group=self.group,
            user=self.member,
            work_date=deadline.period_start,
            time_slot=self.slot,
            is_draft=False,
        )

        self._remind(dry_run=True)
        self.assertEqual(mail.outbox, [])
        self._remind()
        self._remind()

        self.assertEqual(self._recipients(), ["admin@example.com", "other@example.com"])
        deadline.refresh_from_db()
        self.assertIsNone(deadline.reminder_sent_at)
        self.assertIsNotNone(deadline.personal_reminder_sent_at)

    def test_reminder_is_retried_when_sending_failed(self):
        ShiftDeadline.objects.create(
            group=self.group, period_start=self.today, period_end=self.today, deadline_date=self.today
        )
        with (
            mock.patch("django.core.mail.backends.locmem.EmailBackend.send_messages", side_effect=OSError),
            self.assertLogs("shift.personal_notify", "ERROR"),
        ):
            self._remind()
        self.assertIsNone(ShiftDeadline.objects.get().personal_reminder_sent_at)

        self._remind()
        self.assertEqual(len(mail.outbox), 3)

    @override_settings(**LINE_SETTINGS)
    def test_line_errors_never_escape(self):
        body = mock.Mock(read=mock.Mock(side_effect=TimeoutError), close=mock.Mock())
        errors = (
            urllib.error.HTTPError(line.MULTICAST_URL, 500, "error", {}, body),
            http.client.RemoteDisconnected("closed"),
        )
        for error in errors:
            with (
                mock.patch("custom_auth.line.urllib.request.urlopen", side_effect=error),
                self.assertLogs("custom_auth.line", "WARNING"),
            ):
                self.assertEqual(line.multicast(["U"], "text"), set())

    @override_settings(**LINE_SETTINGS)
    def test_reminder_retry_goes_only_to_failed_deliveries(self):
        LineAccount.objects.create(user=self.member, line_user_id="U-member")
        ShiftDeadline.objects.create(
            group=self.group, period_start=self.today, period_end=self.today, deadline_date=self.today
        )
        with (
            mock.patch("custom_auth.line.urllib.request.urlopen", side_effect=OSError),
            self.assertLogs("custom_auth.line", "WARNING"),
        ):
            self._remind()
        self.assertEqual(len(mail.outbox), 3)
        self.assertIsNone(ShiftDeadline.objects.get().personal_reminder_sent_at)

        with mock.patch("custom_auth.line.urllib.request.urlopen") as urlopen:
            self._remind()
            self._remind()

        urlopen.assert_called_once()
        self.assertEqual(len(mail.outbox), 3)
        self.assertIsNotNone(ShiftDeadline.objects.get().personal_reminder_sent_at)

    def test_reminder_is_sent_again_only_when_dates_change(self):
        deadline = ShiftDeadline.objects.create(
            group=self.group, period_start=self.today, period_end=self.today, deadline_date=self.today
        )
        self._remind()
        self.client.force_login(self.admin_user)
        data = {
            "action": "deadline",
            "deadline_id": deadline.id,
            "period_start": self.today,
            "period_end": self.today,
            "deadline_date": self.today,
            "note": "メモだけ変更",
        }
        url = reverse("shift:schedule_settings", args=[self.group.id])
        self.client.post(url, data)
        self._remind()
        self.assertEqual(len(mail.outbox), 3)

        self.client.post(url, {**data, "deadline_date": self.today + timedelta(days=1)})
        self._remind()
        self.assertEqual(len(mail.outbox), 6)

    def test_settings_page(self):
        self.client.force_login(self.member)
        url = reverse("custom_auth:notifications")
        self.assertNotContains(self.client.get(url), "LINE")
        with override_settings(**LINE_SETTINGS):
            self.assertContains(self.client.get(url), "LINEで受け取る")

        self.client.post(url, {"notify_deadline": "on"})

        preference = NotificationPreference.objects.get(user=self.member)
        self.assertFalse(preference.email_enabled)
        self.assertTrue(preference.notify_deadline)
        self.assertFalse(preference.notify_published)
        # 画面に出ていない LINE の設定は変えない
        self.assertTrue(preference.line_enabled)
