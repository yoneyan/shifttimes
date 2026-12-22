"""シフト交代の申請・引き受け・承認の画面"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import redirect, render

from custom_auth.models import UserGroup
from shift import features, personal_notify, swap
from shift.models import ShiftAssignment, ShiftSwapRequest
from shift.views import _get_group_for_user, _today

_NOTE_MAX_LENGTH = 200
_HISTORY_LIMIT = 20


def _int(value):
    return int(value) if value.isdecimal() else 0


def _handle_action(request, group):
    """操作を実行し、関係する人へ知らせる。画面に出すメッセージを返す"""
    action = request.POST.get("action", "")
    user = request.user
    if action == "create":
        target_id = request.POST.get("target", "")
        created = swap.create(
            group,
            user,
            _int(request.POST.get("assignment", "")),
            target_id=_int(target_id) if target_id else None,
            note=request.POST.get("note", "").strip()[:_NOTE_MAX_LENGTH],
        )
        personal_notify.notify_swap_requested(created)
        return "交代を申請しました。"

    request_id = _int(request.POST.get("request_id", ""))
    if action == "accept":
        personal_notify.notify_swap_accepted(swap.accept(group, user, request_id))
        return "交代を引き受けました。管理者が承認すると確定します。"
    if action == "decline":
        declined = swap.decline(group, user, request_id)
        reopened = declined.status == ShiftSwapRequest.OPEN
        personal_notify.notify_swap_closed(declined, "募集中に戻りました" if reopened else "断られました")
        return "交代を断りました。"
    if action == "cancel":
        cancelled = swap.cancel(group, user, request_id)
        personal_notify.notify_swap_closed(cancelled, "取り下げられました")
        return "申請を取り下げました。"
    if action == "approve":
        personal_notify.notify_swap_closed(swap.approve(group, user, request_id), "承認されました")
        return "交代を承認し、担当者を入れ替えました。"
    if action == "reject":
        personal_notify.notify_swap_closed(swap.reject(group, user, request_id), "却下されました")
        return "交代を却下しました。"
    raise swap.SwapError("操作が不正です。")


@login_required
@features.require_feature(features.SWAP)
def swap_requests(request, group_id):
    """シフト交代の一覧と操作"""
    group = _get_group_for_user(request, group_id)
    if request.method == "POST":
        try:
            messages.success(request, _handle_action(request, group))
        except swap.SwapError as err:
            messages.error(request, str(err))
        return redirect("shift:swap_requests", group_id=group.id)

    user = request.user
    memberships = list(
        UserGroup.objects.filter(group=group, user__is_active=True).select_related("user").order_by("user__username")
    )
    membership = next((m for m in memberships if m.user_id == user.id), None)
    is_admin = user.is_staff or bool(membership and membership.is_admin)

    # 管理画面で別のグループへ移されたシフトの内容は、管理者にも見せない
    requests = ShiftSwapRequest.objects.filter(group=group, assignment__group=group).select_related(
        "assignment__time_slot", "requester", "target", "accepted_by"
    )
    if not is_admin:
        # 申請したあとで未公開に戻されたシフトの内容は、メンバーには見せない
        requests = requests.filter(assignment__is_published=True)
    rows = []
    for item in requests.filter(status__in=ShiftSwapRequest.ACTIVE).order_by(
        "assignment__work_date", "assignment__time_slot__start_time", "id"
    ):
        is_target = item.target_id == user.id
        is_open = item.status == ShiftSwapRequest.OPEN
        # 指名された申請は、当事者と管理者だけに見せる
        # 勤務日を過ぎた申請も同じ。引き受けも承認もできないが、終わらせる操作のために残す
        is_past = item.assignment.work_date < _today()
        involved = user.id in (item.requester_id, item.target_id, item.accepted_by_id) or is_admin
        if (item.target_id or is_past) and not involved:
            continue
        rows.append(
            {
                "swap": item,
                "is_past": is_past,
                "can_accept": bool(membership)
                and is_open
                and not is_past
                and item.requester_id != user.id
                and (not item.target_id or is_target),
                "can_decline": is_target or item.accepted_by_id == user.id,
                "can_cancel": item.requester_id == user.id,
                "can_approve": is_admin and not is_open and not is_past,
                "can_reject": is_admin,
            }
        )
    active_assignment_ids = {row["swap"].assignment_id for row in rows}
    context = {
        "group": group,
        "is_admin": is_admin,
        "rows": rows,
        "assignments": [
            assignment
            for assignment in ShiftAssignment.objects.filter(
                group=group, user=user, is_published=True, work_date__gte=_today()
            ).select_related("time_slot")
            if assignment.id not in active_assignment_ids
        ]
        if membership
        else [],
        "members": [m.user for m in memberships if m.user_id != user.id],
        "history": requests.exclude(status__in=ShiftSwapRequest.ACTIVE).order_by("-updated_at")[:_HISTORY_LIMIT]
        if is_admin
        else requests.exclude(status__in=ShiftSwapRequest.ACTIVE)
        .filter(Q(requester=user) | Q(target=user) | Q(accepted_by=user))
        .order_by("-updated_at")[:_HISTORY_LIMIT],
        "note_max_length": _NOTE_MAX_LENGTH,
    }
    return render(request, "shift/swap_requests.html", context)
