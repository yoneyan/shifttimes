from custom_auth.models import Group, UserGroup
from shift import features
from shift.models import AttendanceSetting

ACTIVE_GROUP_STATUS = 1


def shift_admin_groups(request):
    user = request.user
    if not user.is_authenticated:
        return {
            "shift_admin_groups": [],
            "has_shift_admin_groups": False,
            "has_assignment_admin_groups": False,
        }

    if user.is_staff:
        groups = list(Group.objects.filter(status=ACTIVE_GROUP_STATUS).order_by("name"))
    else:
        groups = [
            membership.group
            for membership in (
                UserGroup.objects.filter(user=user, is_admin=True, group__status=ACTIVE_GROUP_STATUS)
                .select_related("group")
                .order_by("group__name")
            )
        ]

    return {
        "shift_admin_groups": groups,
        "has_shift_admin_groups": bool(groups),
        "has_assignment_admin_groups": bool(features.enabled_group_ids(groups, features.ASSIGNMENT)),
    }


def attendance_groups(request):
    """勤怠管理が有効な所属グループがあるかどうか（ナビゲーション表示用）"""
    user = request.user
    if not user.is_authenticated:
        return {"has_attendance_groups": False}

    # スタッフでも、勤怠を入力できるのは所属しているグループだけ
    settings_query = AttendanceSetting.objects.filter(
        is_enabled=True,
        group__status=ACTIVE_GROUP_STATUS,
        group__usergroup__user=user,
    )

    return {"has_attendance_groups": settings_query.exists()}
