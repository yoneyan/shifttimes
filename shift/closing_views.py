"""勤怠の提出・承認・月締めの画面"""

from collections import defaultdict

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from shift import closing, personal_notify
from shift.attendance_views import _attendance_setting, _month_totals, _summary_members
from shift.models import AttendanceApproval, AttendanceClosing, AttendanceRecord
from shift.views import _add_month, _get_group_for_user, _month_bounds, _month_from_value, _today

_NOTE_MAX_LENGTH = 200


def _month_url(name, group, month):
    return "%s?month=%s" % (reverse(name, args=[group.id]), month.strftime("%Y-%m"))


@login_required
@require_POST
def attendance_submit(request, group_id):
    """自分の 1 か月ぶんの勤怠を提出する・提出を取り消す"""
    group = _get_group_for_user(request, group_id, require_member=True)
    month_from, month_to = _month_bounds(_month_from_value(request.POST.get("month", ""), _today()))
    redirect_url = _month_url("shift:attendance", group, month_from)
    if not _attendance_setting(group).is_enabled:
        messages.info(request, "このグループでは勤怠管理が有効になっていません。")
        return redirect("shift:index")
    try:
        if request.POST.get("action") == "withdraw":
            closing.withdraw(group, request.user, month_from)
            messages.success(request, "提出を取り消しました。")
        else:
            closing.submit(group, request.user, month_from, month_to, timezone.now())
            messages.success(request, "%d月の勤怠を提出しました。" % month_from.month)
    except closing.ClosingError as err:
        messages.error(request, str(err))
    return redirect(redirect_url)


def _handle_action(request, group, members, month_from, month_to):
    action = request.POST.get("action", "")
    now = timezone.now()
    member = next((m for m in members if str(m.id) == request.POST.get("user_id", "")), None)

    if action == "close":
        closing.close(group, month_from, month_to, request.user, now)
        return "%d月の勤怠を締めました。" % month_from.month
    if action == "reopen":
        closing.reopen(group, month_from, request.user)
        return "%d月の締めを解除しました。" % month_from.month
    if action == "approve_all":
        targets = {m: request.POST["version_%d" % m.id] for m in members if "version_%d" % m.id in request.POST}
        approved = closing.approve(group, targets, month_from, month_to, request.user, now, only_submitted=True)
        personal_notify.notify_attendance_reviewed(group, approved, month_from, approved=True)
        return "%d人の勤怠を承認しました。" % len(approved)
    if member is None:
        raise closing.ClosingError("対象のメンバーが不正です。")
    if action == "approve":
        targets = {member: request.POST.get("version", "")}
        approved = closing.approve(group, targets, month_from, month_to, request.user, now)
        personal_notify.notify_attendance_reviewed(group, approved, month_from, approved=True)
        return "%s さんの勤怠を承認しました。" % member.get_display_name()
    if action == "return":
        note = request.POST.get("note", "").strip()[:_NOTE_MAX_LENGTH]
        closing.send_back(group, member, month_from, request.user, now, note)
        personal_notify.notify_attendance_reviewed(group, [member], month_from, approved=False, note=note)
        return "%s さんの勤怠を差し戻しました。" % member.get_display_name()
    raise closing.ClosingError("操作が不正です。")


@login_required
def attendance_closing(request, group_id):
    """管理者向けの勤怠の承認と月締め"""
    group = _get_group_for_user(request, group_id, require_admin=True)
    today = _today()
    month_value = request.POST.get("month", "") if request.method == "POST" else request.GET.get("month", "")
    current_month = _month_from_value(month_value, today)
    month_from, month_to = _month_bounds(current_month)
    members = _summary_members(group, month_from, month_to)

    if request.method == "POST":
        if not _attendance_setting(group).is_enabled:
            messages.error(request, "勤怠管理が有効になっていません。")
        else:
            try:
                messages.success(request, _handle_action(request, group, members, month_from, month_to))
            except closing.ClosingError as err:
                messages.error(request, str(err))
        return redirect(_month_url("shift:attendance_closing", group, month_from))

    records = defaultdict(list)
    for record in AttendanceRecord.objects.filter(
        group=group, work_date__gte=month_from, work_date__lte=month_to
    ).select_related("work_type"):
        records[record.user_id].append(record)
    approvals = {
        approval.user_id: approval
        for approval in AttendanceApproval.objects.filter(group=group, month=month_from).select_related("reviewed_by")
    }
    rows = [
        {
            "member": member,
            "approval": approvals.get(member.id),
            "record_count": len(records[member.id]),
            "incomplete_count": sum(1 for record in records[member.id] if closing.is_incomplete(record)),
            "totals": _month_totals(records[member.id]),
            "version": closing.content_version(records[member.id]),
        }
        for member in members
    ]
    unapproved_count = len(closing.unapproved_user_ids(group, month_from, month_to))
    context = {
        "group": group,
        "rows": rows,
        "closing": AttendanceClosing.objects.filter(group=group, month=month_from).select_related("closed_by").first(),
        "unapproved_count": unapproved_count,
        "submitted_count": sum(
            1 for row in rows if row["approval"] and row["approval"].status == AttendanceApproval.SUBMITTED
        ),
        "can_close": not unapproved_count and month_to < today,
        "month_ended": month_to < today,
        "note_max_length": _NOTE_MAX_LENGTH,
        "current_month": current_month,
        "current_month_value": current_month.strftime("%Y-%m"),
        "prev_month": _add_month(current_month, -1),
        "next_month": _add_month(current_month, 1),
        "today_month_value": today.strftime("%Y-%m"),
        "is_current_month": current_month == today.replace(day=1),
    }
    return render(request, "shift/attendance_closing.html", context)
