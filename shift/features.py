"""グループごとにオン・オフできるオプション機能

機能の一覧は ``FEATURES`` で管理する。追加するときは ``FeatureSetting`` に
``<key>_enabled`` のフィールドを足し、ここに登録する。
"""

from dataclasses import dataclass
from functools import wraps

from django.contrib import messages
from django.shortcuts import redirect

from custom_auth.models import UserGroup
from shift.models import FeatureSetting

ASSIGNMENT = "assignment"
COMPARE = "compare"
OVERTIME = "overtime"
SWAP = "swap"
ICAL = "ical"


@dataclass(frozen=True)
class Feature:
    key: str
    label: str
    description: str
    # この機能を使うために、あわせて有効になっている必要がある機能
    requires: str = ""

    @property
    def field_name(self):
        return "%s_enabled" % self.key


FEATURES = {
    feature.key: feature
    for feature in (
        Feature(
            ASSIGNMENT,
            "確定シフト",
            "希望をもとに管理者がシフトを割り当て、公開してメンバーに知らせます。",
        ),
        Feature(
            COMPARE,
            "予実比較",
            "公開した確定シフトと勤怠を比べ、欠勤・遅刻・早退などを一覧にします。",
            requires=ASSIGNMENT,
        ),
        Feature(
            SWAP,
            "シフト交代",
            "公開した確定シフトの交代をメンバーが申請し、ほかの人が引き受けて、管理者が承認します。",
            requires=ASSIGNMENT,
        ),
        Feature(
            ICAL,
            "カレンダー連携",
            "メンバーが自分の確定シフトを、Google カレンダーなどのカレンダーアプリに表示できます。",
            requires=ASSIGNMENT,
        ),
        Feature(
            OVERTIME,
            "残業・深夜の集計",
            "勤怠から、1日8時間・週40時間を超えた残業と、22時〜翌5時の深夜の勤務時間を集計します。",
        ),
    )
}


def get_setting(group):
    """グループのオプション機能の設定（未作成なら、すべて無効の未保存のもの）"""
    return FeatureSetting.objects.filter(group=group).first() or FeatureSetting(group=group)


def _is_enabled(setting, key):
    feature = FEATURES[key]
    if not getattr(setting, feature.field_name):
        return False
    return not feature.requires or _is_enabled(setting, feature.requires)


def is_enabled(group, key):
    """機能が使えるか。前提の機能が無効なら、設定がオンでも使えない"""
    return _is_enabled(get_setting(group), key)


def enabled_features(group):
    """テンプレートの出し分け用に、機能ごとの有効・無効を返す"""
    setting = get_setting(group)
    return {key: _is_enabled(setting, key) for key in FEATURES}


def enabled_group_ids(groups, key):
    """機能が有効なグループの id 集合"""
    return {
        setting.group_id for setting in FeatureSetting.objects.filter(group__in=groups) if _is_enabled(setting, key)
    }


def require_feature(key):
    """機能が無効なグループではビューを開かせない（``group_id`` を受け取るビュー用）

    ``login_required`` の内側に付ける。権限のない人には、機能の有無を見せずに 403 を返す。
    """

    def decorator(view):
        @wraps(view)
        def wrapper(request, group_id, *args, **kwargs):
            from shift.views import _get_group_for_user  # 循環 import を避ける

            group = _get_group_for_user(request, group_id)
            if is_enabled(group, key):
                return view(request, group_id, *args, **kwargs)
            messages.info(request, "このグループでは%sが有効になっていません。" % FEATURES[key].label)
            if (
                request.user.is_staff
                or UserGroup.objects.filter(group=group, user=request.user, is_admin=True).exists()
            ):
                return redirect("shift:feature_settings", group_id=group.id)
            return redirect("shift:index")

        return wrapper

    return decorator
