import json
from datetime import time, timedelta
from io import StringIO
from unittest import mock

from django.apps import apps
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from custom_auth import account_deletion
from custom_auth.models import AccountDeletion, Group, LineAccount, TOTPDevice, UserGroup
from shift.models import AttendanceRecord, ShiftAssignment, ShiftEntry, TimeSlot

User = get_user_model()


class AccountDeletionTests(TestCase):
    """退会とメンバーの完全削除"""

    def setUp(self):
        self.admin_user, self.member, self.other = (self._user(name) for name in ("admin", "member", "other"))
        self.group = Group.objects.create(name="shop", name_jp="店舗")
        self.other_group = Group.objects.create(name="other-shop", name_jp="別店舗")
        UserGroup.objects.create(user=self.admin_user, group=self.group, is_admin=True)
        self.membership = UserGroup.objects.create(user=self.member, group=self.group)
        UserGroup.objects.create(user=self.other, group=self.group)
        self.today = timezone.now().date()
        self.self_url = reverse("custom_auth:delete_account")
        self.member_url = reverse("custom_auth_group:delete_member", args=[self.group.id, self.membership.id])

    def _user(self, name):
        user = User(username=name, username_jp=name, email=f"{name}@example.com", is_active=True)
        user.set_password("pass-%s" % name)
        user.save()
        return user

    def _post(self, url, actor, target, timing="now", **extra):
        self.client.force_login(actor)
        data = {"timing": timing, "username": target.username, "password": "pass-%s" % actor.username, **extra}
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, data)

    def _create_data(self, user):
        slot, _ = TimeSlot.objects.get_or_create(
            group=self.group, name="早番", defaults={"start_time": time(9), "end_time": time(13)}
        )
        common = {"group": self.group, "user": user, "work_date": self.today}
        ShiftEntry.objects.create(**common, time_slot=slot)
        ShiftAssignment.objects.create(**common, time_slot=slot)
        AttendanceRecord.objects.create(**common, start_time=time(9), note="%s のメモ" % user.username)
        removed = AttendanceRecord.objects.create(**common, start_time=time(15), end_time=time(16))
        LogEntry.objects.create(
            user=self.admin_user,
            content_type=ContentType.objects.get_for_model(AttendanceRecord),
            object_id=str(removed.id),
            object_repr=str(user),
            action_flag=CHANGE,
        )
        removed.delete()
        LineAccount.objects.create(user=user, line_user_id="U-%s" % user.username)
        TOTPDevice.objects.create(user=user, title="phone", secret="S")
        user.email = "new-%s" % user.email
        user.save()

    def test_immediate_deletion_leaves_no_trace_of_the_user(self):
        for user in (self.member, self.other):
            self._create_data(user)
        # 履歴のないモデルは、先に消された行の操作ログも名前で探して消す
        for object_repr in ("7[member]", "8[member2]"):
            LogEntry.objects.create(
                user=self.admin_user,
                content_type=ContentType.objects.get_for_model(TOTPDevice),
                object_id="999",
                object_repr=object_repr,
                action_flag=CHANGE,
            )
        user_id = self.member.id

        response = self._post(self.self_url, self.member, self.member)

        self.assertTemplateUsed(response, "done.html")
        self.assertNotIn("_auth_user_id", self.client.session)
        for model in apps.get_models():
            for field in model._meta.concrete_fields:
                if field.related_model is User:
                    self.assertFalse(
                        model._base_manager.filter(**{field.attname: user_id}).exists(), (model.__name__, field.name)
                    )
        self.assertFalse(User.history.filter(id=user_id).exists())
        # 他の人のデータと履歴は残る（操作ログも、本人のぶんだけが消える）
        self.assertEqual(AttendanceRecord.objects.get().user_id, self.other.id)
        self.assertTrue(User.history.filter(id=self.other.id).exists())
        self.assertEqual(set(LogEntry.objects.values_list("object_repr", flat=True)), {str(self.other), "8[member2]"})

    def test_names_in_group_logs_are_anonymized(self):
        details = [
            {"changed": {"fields": ["名前"]}},
            {"added": {"name": "ユーザ・グループ", "object": str(UserGroup.objects.get(user=self.member))}},
            {"added": {"name": "ユーザ・グループ", "object": str(UserGroup.objects.get(user=self.other))}},
        ]
        LogEntry.objects.log_actions(self.admin_user.id, [self.group], CHANGE, change_message=details)
        account_deletion.erase_user(self.member)

        message = LogEntry.objects.get().change_message
        self.assertEqual(
            [detail["added"]["object"] for detail in json.loads(message)[1:]],
            [account_deletion.ERASED_NAME, str(UserGroup.objects.get(user=self.other))],
        )

    def test_reservation_moved_to_another_user_is_not_executed(self):
        deletion = AccountDeletion.objects.create(user=self.member, scheduled_for=self.today)
        lock = account_deletion._lock

        def move_then_lock(*args):
            AccountDeletion.objects.filter(pk=deletion.pk).update(user=self.other)
            return lock(*args)

        with mock.patch("custom_auth.account_deletion._lock", side_effect=move_then_lock):
            self.assertIsNone(account_deletion.run_scheduled(deletion.pk))

        self.assertTrue(User.objects.filter(id=self.member.id).exists())

    def test_group_admins_are_told_when_a_member_leaves(self):
        self._post(self.self_url, self.member, self.member)

        self.assertEqual([m.to for m in mail.outbox], [["member@example.com"], ["admin@example.com"]])

    def test_mail_failure_does_not_stop_deletion(self):
        with (
            mock.patch("custom_auth.account_deletion.send_mail", side_effect=OSError),
            self.assertLogs("custom_auth.account_deletion", "ERROR"),
        ):
            self._post(self.self_url, self.member, self.member)

        self.assertFalse(User.objects.filter(id=self.member.id).exists())

    def test_operator_notification_does_not_contain_personal_data(self):
        with mock.patch("shifttimes.notify.WebhookClient") as client, self.settings(SLACK_WEBHOOK_URL_LOG="https://x"):
            self._post(self.self_url, self.member, self.member)

        texts = [str(call) for call in client.return_value.send.call_args_list if "削除" in str(call)]
        self.assertEqual(len(texts), 1)
        self.assertNotIn("member", texts[0])

    def test_confirmation_is_required(self):
        for extra in ({"password": "wrong"}, {"username": "wrong"}, {"timing": "unknown"}):
            self._post(self.self_url, self.member, self.member, **extra)
            self.assertTrue(User.objects.filter(id=self.member.id).exists(), extra)

    def test_scheduled_deletion_can_be_cancelled(self):
        self._post(self.self_url, self.member, self.member, timing="later")

        deletion = AccountDeletion.objects.get()
        self.assertEqual(deletion.scheduled_for, self.today + timedelta(days=30))
        self.assertContains(self.client.get(reverse("custom_auth:index")), "削除する予定")
        # 本人の退会は、グループ管理者には取り消せない
        self._post(self.member_url, self.admin_user, self.member, cancel="1")
        self.assertTrue(AccountDeletion.objects.exists())

        self._post(self.self_url, self.member, self.member, cancel="1")
        self.assertFalse(AccountDeletion.objects.exists())
        self.assertTrue(User.objects.filter(id=self.member.id).exists())

    def _run_command(self, *args):
        out, err = StringIO(), StringIO()
        call_command("delete_scheduled_accounts", *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_command_deletes_only_due_accounts(self):
        AccountDeletion.objects.create(user=self.member, scheduled_for=self.today)
        AccountDeletion.objects.create(user=self.other, scheduled_for=self.today + timedelta(days=1))

        self._run_command("--dry-run")
        self.assertTrue(User.objects.filter(id=self.member.id).exists())

        out, _ = self._run_command()
        self.assertIn("1件", out)
        self.assertNotIn("member", out)
        self.assertFalse(User.objects.filter(id=self.member.id).exists())
        self.assertTrue(User.objects.filter(id=self.other.id).exists())

    def test_command_rechecks_whether_deletion_is_allowed(self):
        AccountDeletion.objects.create(user=self.admin_user, scheduled_for=self.today)
        AccountDeletion.objects.create(user=self.member, scheduled_for=self.today, group=self.group)
        UserGroup.objects.create(user=self.member, group=self.other_group)

        _, err = self._run_command()

        self.assertEqual(err.count("削除できませんでした"), 2)
        self.assertEqual(User.objects.count(), 3)

    def test_reservation_by_group_is_void_after_leaving_the_group(self):
        AccountDeletion.objects.create(user=self.member, scheduled_for=self.today, group=self.group)
        self.client.force_login(self.member)
        self.client.post(reverse("custom_auth_group:leave", args=[self.group.id]))
        self.assertFalse(AccountDeletion.objects.exists())

        # 管理画面などで所属だけが消えていても、元のグループの予約では削除しない
        AccountDeletion.objects.create(user=self.member, scheduled_for=self.today, group=self.group)
        _, err = self._run_command()
        self.assertIn("削除できませんでした", err)
        self.assertTrue(User.objects.filter(id=self.member.id).exists())

    def test_cancel_checks_the_current_admin_and_reservation(self):
        AccountDeletion.objects.create(user=self.member, scheduled_for=self.today, group=self.group)
        with self.assertRaises(account_deletion.AccountDeletionError):
            account_deletion.cancel(self.member.id, group=self.group, actor=self.other)
        self.assertTrue(AccountDeletion.objects.exists())

        # 本人の申請に置き換わっていたら、管理者には取り消せない
        AccountDeletion.objects.update(group=None)
        self.assertFalse(account_deletion.cancel(self.member.id, group=self.group, actor=self.admin_user))
        self.assertTrue(account_deletion.cancel(self.member.id))

    def test_last_admin_and_staff_cannot_delete_themselves(self):
        self._post(self.self_url, self.admin_user, self.admin_user)
        self.assertTrue(User.objects.filter(id=self.admin_user.id).exists())

        self.other.is_staff = True
        self.other.save()
        self._post(self.self_url, self.other, self.other)
        self.assertTrue(User.objects.filter(id=self.other.id).exists())

    def test_admin_can_delete_member_now_or_later(self):
        self._post(self.member_url, self.admin_user, self.member, timing="later")
        self.assertEqual(AccountDeletion.objects.get().group, self.group)
        members_url = reverse("custom_auth_group:members", args=[self.group.id])
        self.assertContains(self.client.get(members_url), "削除予定")
        self._post(self.member_url, self.admin_user, self.member, cancel="1")
        self.assertFalse(AccountDeletion.objects.exists())

        self.assertRedirects(self._post(self.member_url, self.admin_user, self.member), members_url)
        self.assertFalse(User.objects.filter(id=self.member.id).exists())

    def test_admin_cannot_delete_member_of_other_groups(self):
        UserGroup.objects.create(user=self.member, group=self.other_group)

        response = self._post(self.member_url, self.admin_user, self.member)

        self.assertContains(response, "他のグループにも所属")
        self.assertTrue(User.objects.filter(id=self.member.id).exists())

    def test_non_admin_cannot_delete_member(self):
        self._post(self.member_url, self.other, self.member)

        self.assertTrue(User.objects.filter(id=self.member.id).exists())
        with self.assertRaises(account_deletion.AccountDeletionError):
            account_deletion.delete_now(self.member.id, group=self.group, actor=self.other)

    def test_deletion_from_django_admin_also_erases_history(self):
        self.admin_user.is_staff = True
        self.admin_user.save()
        self.client.force_login(self.admin_user)

        self.client.post(reverse("admin:custom_auth_user_delete", args=[self.member.id]), {"post": "yes"})

        self.assertFalse(User.objects.filter(id=self.member.id).exists())
        self.assertFalse(User.history.filter(id=self.member.id).exists())
