from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from custom_auth import account_deletion
from custom_auth.models import Group, UserGroup
from shift.models import FeatureSetting, ShiftAssignment, ShiftSwapRequest, TimeSlot


class ShiftSwapTests(TestCase):
    """シフト交代の申請・引き受け・承認"""

    def setUp(self):
        user_model = get_user_model()
        self.admin_user, self.member, self.other, self.third, self.outsider = (
            user_model.objects.create(username=name, username_jp=name, email=f"{name}@example.com", is_active=True)
            for name in ("admin", "member", "other", "third", "outsider")
        )
        self.group = Group.objects.create(name="shop", name_jp="店舗")
        UserGroup.objects.create(user=self.admin_user, group=self.group, is_admin=True)
        for user in (self.member, self.other, self.third):
            UserGroup.objects.create(user=user, group=self.group)
        self.features = FeatureSetting.objects.create(group=self.group, assignment_enabled=True, swap_enabled=True)
        self.slot = TimeSlot.objects.create(group=self.group, name="早番", start_time=time(9), end_time=time(13))
        self.day = timezone.now().date() + timedelta(days=3)
        self.assignment = self._assign(self.member)
        self.url = reverse("shift:swap_requests", args=[self.group.id])

    def _assign(self, user, day=None, slot=None, published=True):
        return ShiftAssignment.objects.create(
            group=self.group, user=user, work_date=day or self.day, time_slot=slot or self.slot, is_published=published
        )

    def _post(self, user, action, **data):
        self.client.force_login(user)
        swap = ShiftSwapRequest.objects.order_by("-id").first()
        mail.outbox = []
        return self.client.post(self.url, {"action": action, "request_id": swap.id if swap else "", **data})

    def _create(self, user=None, assignment=None, **data):
        return self._post(user or self.member, "create", assignment=(assignment or self.assignment).id, **data)

    def _status(self):
        swap = ShiftSwapRequest.objects.order_by("-id").first()
        return swap.status if swap else None

    def _recipients(self):
        return sorted(address.split("@")[0] for message in mail.outbox for address in message.to)

    def _owner(self):
        self.assignment.refresh_from_db()
        return self.assignment.user

    def test_full_flow_reassigns_after_approval(self):
        self._create(note="通院のため")
        self.assertEqual(self._recipients(), ["admin", "other", "third"])
        self.assertIn("通院のため", mail.outbox[0].body)

        self._post(self.other, "accept")
        self.assertEqual(self._recipients(), ["admin", "member"])
        self.assertEqual(self._owner(), self.member)

        self._post(self.admin_user, "approve")
        self.assertEqual(self._status(), "approved")
        self.assertEqual(self._owner(), self.other)
        self.assertTrue(self.assignment.is_published)
        self.assertEqual(self._recipients(), ["member", "other"])
        # 結果は当事者の履歴に出る
        for user, count in ((self.member, 1), (self.other, 1), (self.third, 0)):
            self.client.force_login(user)
            self.assertEqual(len(self.client.get(self.url).context["history"]), count)

    def test_only_admin_can_approve_or_reject(self):
        self._create()
        self._post(self.other, "accept")
        for action in ("approve", "reject"):
            for user in (self.other, self.member):
                self._post(user, action)
        self.assertEqual(self._status(), "accepted")

        self._post(self.admin_user, "reject")
        self.assertEqual((self._status(), self._owner()), ("rejected", self.member))

    def test_cannot_approve_before_someone_accepts(self):
        self._create()
        self._post(self.admin_user, "approve")

        self.assertEqual(self._status(), "open")

    def test_cannot_request_invalid_shift(self):
        past = self._assign(self.member, day=timezone.now().date() - timedelta(days=1))
        draft = self._assign(self.member, day=self.day + timedelta(days=1), published=False)
        for assignment in (past, draft, self._assign(self.other)):
            self._create(assignment=assignment)
        self.assertIsNone(self._status())

        self._create()
        self._create()
        self.assertEqual(ShiftSwapRequest.objects.count(), 1)

    def test_designated_request_is_private_to_the_target(self):
        self._create(target=self.other.id)
        self.assertEqual(self._recipients(), ["other"])

        self._post(self.third, "accept")
        self.assertEqual(self._status(), "open")
        self.assertEqual(self.client.get(self.url).context["rows"], [])

        self._post(self.other, "decline")
        self.assertEqual(self._status(), "rejected")
        self.assertIn("断られました", mail.outbox[0].subject)

    def test_target_must_be_another_member(self):
        for user in (self.member, self.outsider):
            self._create(target=user.id)

        self.assertIsNone(self._status())

    def test_declining_after_accepting_reopens_the_request(self):
        self._create()
        self._post(self.other, "accept")
        self._post(self.third, "decline")
        self.assertEqual(self._status(), "accepted")
        self._post(self.other, "decline")
        self.assertEqual(self._status(), "open")
        self._post(self.third, "accept")
        self.assertEqual(ShiftSwapRequest.objects.get().accepted_by, self.third)

    def test_requester_can_cancel(self):
        self._create()
        self._post(self.other, "cancel")
        self.assertEqual(self._status(), "open")
        self._post(self.member, "accept")
        self.assertEqual(self._status(), "open")
        self._post(self.member, "cancel")
        self.assertEqual(self._status(), "cancelled")

    def test_member_with_overlapping_shift_cannot_take_over(self):
        overlapping = TimeSlot.objects.create(group=self.group, name="中番", start_time=time(12), end_time=time(16))
        self._assign(self.other, slot=overlapping)
        self._create()
        self._post(self.other, "accept")
        self.assertEqual(self._status(), "open")

        # 未公開の割り当ては引き受けるときには知らせず、承認のときに確かめる
        self._assign(self.third, slot=overlapping, published=False)
        self._post(self.third, "accept")
        self.assertEqual(self._status(), "accepted")
        self._post(self.admin_user, "approve")
        self.assertEqual((self._status(), self._owner()), ("accepted", self.member))

    def test_cannot_approve_when_the_taker_left_the_group(self):
        self._create()
        self._post(self.other, "accept")
        UserGroup.objects.filter(user=self.other).delete()
        self._post(self.admin_user, "approve")

        self.assertEqual(self._owner(), self.member)

    def test_cannot_approve_when_the_taker_is_inactive(self):
        self._create()
        self._post(self.other, "accept")
        get_user_model().objects.filter(id=self.other.id).update(is_active=False)
        self._post(self.admin_user, "approve")
        self.assertEqual((self._status(), self._owner()), ("accepted", self.member))

        self._post(self.admin_user, "reject")
        self.assertEqual(self._status(), "rejected")

    def _save_cell(self, *slots):
        """管理者がシフト作成の画面で、member の割り当てを slots に置き換える"""
        self.client.force_login(self.admin_user)
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("shift:assignment", args=[self.group.id]),
                {
                    "user_id": self.member.id,
                    "work_date": self.day.isoformat(),
                    "month": self.day.strftime("%Y-%m"),
                    "time_slot": [slot.id for slot in slots],
                },
            )

    def test_removing_the_assignment_notifies_both_sides(self):
        self._create()
        self._post(self.other, "accept")
        self._save_cell(self.slot)
        self.assertEqual((self._status(), self._recipients()), ("accepted", []))

        self._save_cell()
        self.assertFalse(ShiftSwapRequest.objects.exists())
        self.assertEqual(self._recipients(), ["member", "other"])
        self.assertIn("シフト交代が終了しました", mail.outbox[0].subject)
        self.assertIn("割り当てを外した", mail.outbox[0].body)
        self.assertIn(self.day.strftime("%Y/%m/%d"), mail.outbox[0].body)

    def test_removing_the_assignment_notifies_the_designated_target(self):
        self._create(target=self.third.id)
        self._save_cell()

        self.assertEqual(self._recipients(), ["member", "third"])

    def test_removing_the_assignment_does_not_notify_finished_requests(self):
        self._create()
        self._post(self.member, "cancel")
        self._save_cell()

        self.assertEqual(self._recipients(), [])

    def test_leaving_the_group_releases_requests(self):
        self._create()
        self._post(self.other, "accept")
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("custom_auth_group:leave", args=[self.group.id]))
        self.assertEqual(self._recipients(), ["member"])
        self.assertIn("募集中に戻りました", mail.outbox[0].subject)
        request = ShiftSwapRequest.objects.get()
        self.assertEqual((request.status, request.accepted_by), ("open", None))

        self._post(self.member, "cancel")
        self._create(target=self.third.id)
        self.client.force_login(self.third)
        self.client.post(reverse("custom_auth_group:leave", args=[self.group.id]))
        self.assertEqual(self._status(), "rejected")

        # 申請した本人が抜けると、シフトごと消える
        self.client.force_login(self.member)
        self.client.post(reverse("custom_auth_group:leave", args=[self.group.id]))
        self.assertFalse(ShiftSwapRequest.objects.exists())

    def test_erasing_the_taker_keeps_the_request(self):
        self._create()
        self._post(self.other, "accept")
        mail.outbox = []
        other_id = self.other.id
        with self.captureOnCommitCallbacks(execute=True):
            account_deletion.delete_now(other_id)

        self.assertEqual(self._status(), "open")
        self.assertFalse(ShiftSwapRequest.history.filter(accepted_by_id=other_id).exists())
        self.assertIn("シフト交代が募集中に戻りました", " ".join(message.subject for message in mail.outbox))

    def test_erasing_the_taker_directly_also_keeps_the_request(self):
        """Django 管理画面からの削除は erase_user を直接呼ぶ"""
        self._create()
        self._post(self.other, "accept")
        account_deletion.erase_user(self.other)

        self.assertEqual(self._status(), "open")

    def test_unpublished_assignment_is_hidden_from_members(self):
        self._create()
        ShiftAssignment.objects.filter(id=self.assignment.id).update(is_published=False)
        for user, count in ((self.member, 0), (self.other, 0), (self.admin_user, 1)):
            self.client.force_login(user)
            self.assertEqual(len(self.client.get(self.url).context["rows"]), count)

    def test_cannot_approve_after_the_assignment_moved_to_another_group(self):
        self._create()
        self._post(self.other, "accept")
        ShiftAssignment.objects.update(group=Group.objects.create(name="other-shop", name_jp="別店舗"))
        self._post(self.admin_user, "approve")

        self.assertEqual((self._status(), self._owner()), ("accepted", self.member))
        self.assertEqual(self.client.get(self.url).context["rows"], [])

    def test_request_left_in_the_previous_group_does_not_block_a_new_one(self):
        self._create()
        other_group = Group.objects.create(name="other-shop", name_jp="別店舗")
        ShiftSwapRequest.objects.update(group=other_group)
        self._create()

        self.assertEqual(
            list(ShiftSwapRequest.objects.order_by("id").values_list("status", "group")),
            [("cancelled", other_group.id), ("open", self.group.id)],
        )

    def test_past_request_can_only_be_closed(self):
        self._create()
        self._post(self.other, "accept")
        ShiftAssignment.objects.update(work_date=timezone.now().date() - timedelta(days=1))
        self._post(self.admin_user, "approve")
        self.assertEqual(self._status(), "accepted")

        row = self.client.get(self.url).context["rows"][0]
        self.assertEqual((row["can_approve"], row["can_reject"]), (False, True))
        self.client.force_login(self.third)
        self.assertEqual(self.client.get(self.url).context["rows"], [])
        self.client.force_login(self.member)
        self.assertTrue(self.client.get(self.url).context["rows"][0]["can_cancel"])
        self._post(self.admin_user, "reject")
        self.assertEqual(self._status(), "rejected")

    def test_result_does_not_reveal_an_unpublished_shift(self):
        self._create()
        ShiftAssignment.objects.update(is_published=False)
        self._post(self.admin_user, "reject")

        self.assertEqual(self._recipients(), ["member"])
        self.assertNotIn(self.day.strftime("%Y/%m/%d"), mail.outbox[0].body)
        self.assertNotIn("早番", mail.outbox[0].body)

    def test_status_cannot_be_edited_in_django_admin(self):
        self._create()
        staff = get_user_model().objects.create(
            username="staff", email="staff@example.com", is_active=True, is_staff=True
        )
        self.client.force_login(staff)
        url = reverse("admin:shift_shiftswaprequest_change", args=[ShiftSwapRequest.objects.get().id])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.post(url, {"status": "approved"}).status_code, 403)
        self.assertEqual(self._status(), "open")

    def test_access_and_feature_toggle(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.url).status_code, 403)

        self.client.force_login(self.member)
        member_page = reverse("shift:assignment_member", args=[self.group.id])
        self.assertContains(self.client.get(member_page), self.url)
        self.assertContains(self.client.get(self.url), "交代を申請する")

        self.features.swap_enabled = False
        self.features.save()
        self.assertNotContains(self.client.get(member_page), self.url)
        self._create()
        self.assertIsNone(self._status())
