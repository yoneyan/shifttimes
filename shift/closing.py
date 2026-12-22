"""勤怠の月ごとの提出・承認と、月締め

状態は 2 段階で持つ。

* ``AttendanceApproval`` — メンバー × 月。提出済み・承認済み・差し戻し（行がなければ未提出）
* ``AttendanceClosing`` — グループ × 月。行があれば締め済み

勤怠を書き換える処理は、必ず ``locked()`` の中で ``edit_error()`` を確かめてから行う。
"""

from contextlib import contextmanager

from django.db import transaction
from django.db.models import Q

from custom_auth.models import UserGroup
from shift.models import AttendanceApproval, AttendanceClosing, AttendanceRecord, AttendanceSetting


class ClosingError(Exception):
    """提出・承認・月締めができないときのエラー（メッセージは画面にそのまま出す）"""


@contextmanager
def locked(group):
    """グループの勤怠の書き込みを直列にする

    承認や月締めの判定と、同時に送られた勤怠の変更がすれ違わないよう、設定の行をロックする。
    """
    AttendanceSetting.objects.get_or_create(group=group)
    with transaction.atomic():
        AttendanceSetting.objects.select_for_update().get(group=group)
        yield


def is_closed(group, month):
    return AttendanceClosing.objects.filter(group=group, month=month.replace(day=1)).exists()


def get_approval(group, user, month):
    return AttendanceApproval.objects.filter(group=group, user=user, month=month.replace(day=1)).first()


def edit_error(group, user, work_date, by_admin=False):
    """その日の勤怠を変更できない理由（変更できるなら空文字）"""
    if is_closed(group, work_date):
        return "%d年%d月の勤怠は締められているため、変更できません。" % (work_date.year, work_date.month)
    approval = get_approval(group, user, work_date)
    if approval and approval.status == AttendanceApproval.APPROVED:
        return "この月の勤怠は承認済みのため、変更できません。" + (
            "先に承認を取り消してください。" if by_admin else "修正が必要な場合は管理者に依頼してください。"
        )
    if approval and approval.status == AttendanceApproval.SUBMITTED and not by_admin:
        return "この月の勤怠は提出済みのため、変更できません。先に提出を取り消してください。"
    return ""


def locked_months(group):
    """管理者でも変更できない勤怠の (締めた月の集合, 承認済みの (ユーザ ID, 月) の集合)"""
    closed = set(AttendanceClosing.objects.filter(group=group).values_list("month", flat=True))
    approved = set(
        AttendanceApproval.objects.filter(group=group, status=AttendanceApproval.APPROVED).values_list(
            "user_id", "month"
        )
    )
    return closed, approved


def _month_records(group, month_from, month_to):
    return AttendanceRecord.objects.filter(group=group, work_date__gte=month_from, work_date__lte=month_to)


def content_version(records):
    """勤怠の内容が変わったかを確かめるための値（画面で見た内容と違うものを承認しないために使う）"""
    latest = max((record.updated_at for record in records), default=None)
    return "%d-%s" % (len(records), latest.isoformat() if latest else "")


def is_incomplete(record):
    return record.start_time is None or record.end_time is None


def _check_admin(group, actor):
    if actor.is_staff:
        return
    if not UserGroup.objects.select_for_update().filter(group=group, user=actor, is_admin=True).exists():
        raise ClosingError("このグループの管理者権限がありません。")


def _check_open(group, month):
    if is_closed(group, month):
        raise ClosingError("この月は締められています。先に締めを解除してください。")


def _set_status(group, user, month, status, now, reviewer=None, note=""):
    approval = get_approval(group, user, month) or AttendanceApproval(group=group, user=user, month=month)
    approval.status = status
    approval.note = note
    if status == AttendanceApproval.SUBMITTED:
        approval.submitted_at = now
        approval.reviewed_at = None
        approval.reviewed_by = None
    else:
        approval.reviewed_at = now
        approval.reviewed_by = reviewer
    approval.save()
    return approval


def submit(group, user, month_from, month_to, now):
    """本人が 1 か月ぶんの勤怠を提出する"""
    with locked(group):
        _check_open(group, month_from)
        if month_from > now.date():
            raise ClosingError("まだ始まっていない月は提出できません。")
        approval = get_approval(group, user, month_from)
        if approval and approval.status in (AttendanceApproval.SUBMITTED, AttendanceApproval.APPROVED):
            raise ClosingError("この月の勤怠はすでに提出しています。")
        records = list(_month_records(group, month_from, month_to).filter(user=user))
        if not records:
            raise ClosingError("この月の勤怠がありません。")
        if any(is_incomplete(record) for record in records):
            raise ClosingError("出勤または退勤が未記録の勤怠があります。修正してから提出してください。")
        return _set_status(group, user, month_from, AttendanceApproval.SUBMITTED, now)


def withdraw(group, user, month_from):
    """本人が提出を取り消す（承認されたあとは取り消せない）"""
    with locked(group):
        _check_open(group, month_from)
        approval = get_approval(group, user, month_from)
        if not approval or approval.status != AttendanceApproval.SUBMITTED:
            raise ClosingError("取り消せる提出がありません。")
        approval.delete()


def approve(group, targets, month_from, month_to, actor, now, only_submitted=False):
    """勤怠を承認する。targets は {ユーザ: 画面で見た内容の content_version}

    only_submitted を指定すると、提出済みの人だけを承認する。承認したユーザのリストを返す。
    1 人でも承認できない人がいれば ClosingError を送出し、誰も承認しない。
    """
    with locked(group):
        _check_admin(group, actor)
        _check_open(group, month_from)
        approved = []
        for user, version in targets.items():
            approval = get_approval(group, user, month_from)
            status = approval.status if approval else ""
            if status == AttendanceApproval.APPROVED or (only_submitted and status != AttendanceApproval.SUBMITTED):
                continue
            name = user.get_display_name()
            records = list(_month_records(group, month_from, month_to).filter(user=user))
            if not records:
                raise ClosingError("%s さんの勤怠がありません。" % name)
            if any(is_incomplete(record) for record in records):
                raise ClosingError("%s さんに、出勤または退勤が未記録の勤怠があります。" % name)
            if version != content_version(records):
                raise ClosingError("%s さんの勤怠が変更されました。内容を確認し直してください。" % name)
            _set_status(group, user, month_from, AttendanceApproval.APPROVED, now, reviewer=actor)
            approved.append(user)
        return approved


def send_back(group, user, month_from, actor, now, note=""):
    """提出または承認を取り消し、本人が修正できる状態に戻す"""
    with locked(group):
        _check_admin(group, actor)
        _check_open(group, month_from)
        approval = get_approval(group, user, month_from)
        if not approval or approval.status == AttendanceApproval.RETURNED:
            raise ClosingError("差し戻せる提出がありません。")
        return _set_status(group, user, month_from, AttendanceApproval.RETURNED, now, reviewer=actor, note=note)


def unapproved_user_ids(group, month_from, month_to):
    """勤怠があるのに承認されていない人"""
    approved_ids = AttendanceApproval.objects.filter(
        group=group, month=month_from, status=AttendanceApproval.APPROVED
    ).values("user_id")
    return set(
        _month_records(group, month_from, month_to)
        .filter(~Q(user_id__in=approved_ids))
        .values_list("user_id", flat=True)
    )


def close(group, month_from, month_to, actor, now):
    """1 か月ぶんの勤怠を締める"""
    with locked(group):
        _check_admin(group, actor)
        if is_closed(group, month_from):
            raise ClosingError("この月はすでに締められています。")
        if month_to >= now.date():
            raise ClosingError("月が終わってから締めてください。")
        unapproved = unapproved_user_ids(group, month_from, month_to)
        if unapproved:
            raise ClosingError("承認していない人が %d 人います。全員を承認してから締めてください。" % len(unapproved))
        AttendanceClosing.objects.create(group=group, month=month_from, closed_at=now, closed_by=actor)


def reopen(group, month_from, actor):
    """締めを解除する（承認は残るので、修正するにはさらに差し戻しが必要）"""
    with locked(group):
        _check_admin(group, actor)
        closing = AttendanceClosing.objects.filter(group=group, month=month_from).first()
        if closing is None:
            raise ClosingError("この月は締められていません。")
        closing.delete()
