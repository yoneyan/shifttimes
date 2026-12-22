from datetime import time
from importlib import import_module

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from custom_auth.models import Group, UserGroup
from shift import features
from shift.models import FeatureSetting, ShiftAssignment, TimeSlot


class FeatureSettingTests(TestCase):
    """オプション機能のオン・オフ"""

    def setUp(self):
        user_model = get_user_model()
        self.admin_user, self.member, self.outsider = (
            user_model.objects.create(username=name, username_jp=name, email=f"{name}@example.com", is_active=True)
            for name in ("admin", "member", "outsider")
        )
        self.group = Group.objects.create(name="shop", name_jp="店舗")
        UserGroup.objects.create(user=self.admin_user, group=self.group, is_admin=True)
        UserGroup.objects.create(user=self.member, group=self.group)
        self.settings_url = reverse("shift:feature_settings", args=[self.group.id])

    def _url(self, name):
        return reverse("shift:%s" % name, args=[self.group.id])

    def test_features_are_off_by_default_and_have_no_entry_points(self):
        self.client.force_login(self.admin_user)

        self.assertNotContains(self.client.get(reverse("shift:index")), "確定シフト")
        admin_page = self.client.get(reverse("custom_auth_group:admin_home", args=[self.group.id]))
        self.assertNotContains(admin_page, "シフト作成")
        self.assertNotContains(admin_page, "予実比較")
        self.assertContains(admin_page, self.settings_url)

    def test_disabled_feature_redirects_by_role(self):
        self.client.force_login(self.admin_user)
        for name in ("assignment", "assignment_member", "assignment_compare"):
            self.assertRedirects(self.client.get(self._url(name)), self.settings_url)
        self.assertRedirects(self.client.get(reverse("shift:assignment_index")), reverse("shift:index"))

        self.client.force_login(self.member)
        self.assertRedirects(self.client.get(self._url("assignment_member")), reverse("shift:index"))

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self._url("assignment_member")).status_code, 403)

    def test_disabled_feature_rejects_changes(self):
        slot = TimeSlot.objects.create(group=self.group, name="早番", start_time=time(9), end_time=time(13))
        self.client.force_login(self.admin_user)
        self.client.post(
            self._url("assignment"),
            {"user_id": self.member.id, "work_date": timezone.now().date().isoformat(), "time_slot": [slot.id]},
        )

        self.assertFalse(ShiftAssignment.objects.exists())

    def test_admin_can_turn_features_on_and_off(self):
        self.client.force_login(self.admin_user)
        self.client.post(self.settings_url, {"assignment_enabled": "on", "compare_enabled": "on"})

        self.assertEqual(self.client.get(self._url("assignment")).status_code, 200)
        self.assertEqual(self.client.get(self._url("assignment_compare")).status_code, 200)
        self.assertContains(self.client.get(reverse("shift:index")), "確定シフト")

        self.client.post(self.settings_url, {"compare_enabled": "on"})
        self.assertFalse(features.is_enabled(self.group, features.ASSIGNMENT))
        # 前提の確定シフトがオフなら、予実比較も使えない
        self.assertFalse(features.is_enabled(self.group, features.COMPARE))

    def test_empty_post_turns_everything_off(self):
        FeatureSetting.objects.create(group=self.group, assignment_enabled=True, compare_enabled=True)
        self.client.force_login(self.admin_user)

        self.client.post(self.settings_url, {})

        self.assertFalse(FeatureSetting.objects.get().assignment_enabled)

    def test_only_group_admin_can_change_settings(self):
        for user in (self.member, self.outsider):
            self.client.force_login(user)
            self.assertEqual(self.client.post(self.settings_url, {"assignment_enabled": "on"}).status_code, 403)
        self.assertFalse(FeatureSetting.objects.exists())

    def test_migration_keeps_features_on_for_groups_in_use(self):
        slot = TimeSlot.objects.create(group=self.group, name="早番", start_time=time(9), end_time=time(13))
        ShiftAssignment.objects.create(
            group=self.group, user=self.member, work_date=timezone.now().date(), time_slot=slot
        )
        unused = Group.objects.create(name="unused", name_jp="未使用")

        import_module("shift.migrations.0017_feature_setting").enable_for_groups_in_use(apps, None)

        self.assertTrue(features.is_enabled(self.group, features.COMPARE))
        self.assertFalse(features.is_enabled(unused, features.ASSIGNMENT))
