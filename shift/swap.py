"""公開済みの確定シフトの交代

流れは 申請（募集中）→ 引き受け → 管理者の承認 で、承認すると担当者が入れ替わる。
状態を変える処理は、グループの所属をロックしてから条件を確かめ直す（割り当ての保存・公開・
メンバーの削除と同じロックなので、これらとすれ違わない）。
"""

from contextlib import contextmanager
from functools import partial

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from custom_auth.models import UserGroup
from shift import personal_notify
from shift.models import ShiftAssignment, ShiftSwapRequest


class SwapError(Exception):
    """交代の手続きができないときのエラー（メッセージは画面にそのまま出す）"""


@contextmanager
def _locked(group):
    """グループの所属をロックし、{ユーザ ID: 所属} を渡す"""
    with transaction.atomic():
        yield {
            membership.user_id: membership
            for membership in UserGroup.objects.select_for_update(of=("self",))
            .filter(group=group)
            .order_by("id")
            .select_related("user")
        }


def _require_member(memberships, user):
    if user.id not in memberships:
        raise SwapError("このグループに所属していません。")


def _require_admin(memberships, user):
    membership = memberships.get(user.id)
    if not user.is_staff and not (membership and membership.is_admin):
        raise SwapError("このグループの管理者権限がありません。")


def _get_request(group, request_id, *statuses):
    swap = (
        ShiftSwapRequest.objects.select_for_update(of=("self",))
        .select_related("assignment__time_slot", "requester", "target", "accepted_by")
        .filter(group=group, id=request_id)
        .first()
    )
    if swap is None:
        raise SwapError("対象の申請が見つかりません。")
    if swap.status not in statuses:
        raise SwapError("この申請の状態が変わっています。内容を確認し直してください。")
    return swap


def _check_assignment(assignment, group, requester_id):
    # 申請したあとに、管理画面で担当者・グループ・公開状態が変えられていることがある
    if assignment.group_id != group.id or assignment.user_id != requester_id or not assignment.is_published:
        raise SwapError("このシフトの内容が変わったため、交代できません。")
    if assignment.work_date < timezone.now().date():
        raise SwapError("過去のシフトは交代できません。")


def _check_free(user, assignment, include_unpublished):
    """交代する人が、重なる時間帯のシフトにすでに入っていないか"""
    others = ShiftAssignment.objects.filter(
        group=assignment.group_id,
        user=user,
        work_date=assignment.work_date,
        time_slot__start_time__lt=assignment.time_slot.end_time,
        time_slot__end_time__gt=assignment.time_slot.start_time,
    )
    if not include_unpublished:
        # 未公開の割り当てがあることは、メンバーには知らせない
        others = others.filter(is_published=True)
    if others.exists():
        raise SwapError("%s さんは、重なる時間帯のシフトに入っています。" % user.get_display_name())


def create(group, user, assignment_id, target_id=None, note=""):
    """自分のシフトの交代を申請する。target_id を渡すと、その人だけが引き受けられる"""
    with _locked(group) as memberships:
        _require_member(memberships, user)
        assignment = (
            ShiftAssignment.objects.select_for_update(of=("self",))
            .select_related("time_slot")
            .filter(group=group, user=user, id=assignment_id)
            .first()
        )
        if assignment is None:
            raise SwapError("対象のシフトが見つかりません。")
        _check_assignment(assignment, group, user.id)
        active = ShiftSwapRequest.objects.filter(assignment=assignment, status__in=ShiftSwapRequest.ACTIVE)
        for stale in active.exclude(group=group):
            # シフトが別のグループから移されたときに残った申請は、元のグループの画面からは操作できない
            stale.status = ShiftSwapRequest.CANCELLED
            stale.save()
        if active.exists():
            raise SwapError("このシフトはすでに交代を申請しています。")
        target = None
        if target_id is not None:
            membership = memberships.get(target_id)
            if membership is None or target_id == user.id or not membership.user.is_active:
                raise SwapError("交代を頼む相手が不正です。")
            target = membership.user
            _check_free(target, assignment, include_unpublished=False)
        return ShiftSwapRequest.objects.create(
            group=group, assignment=assignment, requester=user, target=target, note=note
        )


def accept(group, user, request_id):
    """ほかの人の申請を引き受ける"""
    with _locked(group) as memberships:
        _require_member(memberships, user)
        swap = _get_request(group, request_id, ShiftSwapRequest.OPEN)
        if swap.requester_id == user.id or (swap.target_id and swap.target_id != user.id):
            raise SwapError("この申請は引き受けられません。")
        _check_assignment(swap.assignment, group, swap.requester_id)
        _check_free(user, swap.assignment, include_unpublished=False)
        swap.accepted_by = user
        swap.status = ShiftSwapRequest.ACCEPTED
        swap.save()
        return swap


def decline(group, user, request_id):
    """引き受けをやめる・指名された申請を断る

    指名された人が断ったときは、ほかに引き受けられる人がいないので申請を終わりにする。
    """
    with _locked(group):
        swap = _get_request(group, request_id, ShiftSwapRequest.OPEN, ShiftSwapRequest.ACCEPTED)
        if swap.target_id == user.id:
            swap.status = ShiftSwapRequest.REJECTED
        elif swap.accepted_by_id == user.id:
            swap.status = ShiftSwapRequest.OPEN
        else:
            raise SwapError("この申請は引き受けていません。")
        swap.accepted_by = None
        swap.save()
        return swap


def cancel(group, user, request_id):
    """申請した本人が取り下げる"""
    with _locked(group):
        swap = _get_request(group, request_id, *ShiftSwapRequest.ACTIVE)
        if swap.requester_id != user.id:
            raise SwapError("自分の申請だけを取り下げられます。")
        swap.status = ShiftSwapRequest.CANCELLED
        swap.save()
        return swap


def approve(group, actor, request_id):
    """管理者が承認し、シフトの担当者を入れ替える"""
    with _locked(group) as memberships:
        _require_admin(memberships, actor)
        # create() と同じ 確定シフト → 申請 の順にロックする（逆順だとデッドロックしうる）
        assignment = (
            ShiftAssignment.objects.select_for_update(of=("self",))
            .select_related("time_slot")
            .filter(swap_requests__group=group, swap_requests__id=request_id)
            .first()
        )
        swap = _get_request(group, request_id, ShiftSwapRequest.ACCEPTED)
        if swap.accepted_by_id not in memberships:
            raise SwapError("引き受けた人がグループから外れています。却下してください。")
        if not memberships[swap.accepted_by_id].user.is_active:
            # 無効なユーザーはシフト作成の画面に出ないので、入れ替えると欠員に気付けなくなる
            raise SwapError("引き受けた人のアカウントが無効になっています。却下してください。")
        _check_assignment(assignment, group, swap.requester_id)
        _check_free(swap.accepted_by, assignment, include_unpublished=True)
        assignment.user = swap.accepted_by
        assignment.save(update_fields=["user", "updated_at"])
        swap.status = ShiftSwapRequest.APPROVED
        swap.reviewed_by = actor
        swap.save()
        return swap


def reject(group, actor, request_id):
    """管理者が却下する"""
    with _locked(group) as memberships:
        _require_admin(memberships, actor)
        swap = _get_request(group, request_id, *ShiftSwapRequest.ACTIVE)
        swap.status = ShiftSwapRequest.REJECTED
        swap.reviewed_by = actor
        swap.save()
        return swap


def notify_assignments_removed(assignment_ids):
    """確定シフトと一緒に消える申請を、申請した人と相手へ知らせる（シフトを消す前に、同じトランザクションで呼ぶ）"""
    active = (
        ShiftSwapRequest.objects.select_for_update(of=("self",))
        .select_related("group", "assignment__time_slot", "requester", "target", "accepted_by")
        .filter(assignment_id__in=assignment_ids, status__in=ShiftSwapRequest.ACTIVE)
    )
    for swap in active:
        transaction.on_commit(partial(personal_notify.notify_swap_shift_removed, swap), robust=True)


def release_member(group_id, user_id):
    """グループを抜けた人が相手になっている申請を片付ける（所属をロックした中で呼ぶ）

    指名されていた申請は終わりにし、引き受けていただけの申請は募集中に戻して、申請した人へ知らせる。
    抜けた人自身の申請は、確定シフトの削除と一緒に消える。
    """
    active = (
        ShiftSwapRequest.objects.select_for_update(of=("self",))
        .select_related("group", "assignment__time_slot", "requester")
        .filter(group_id=group_id, status__in=ShiftSwapRequest.ACTIVE)
        .exclude(requester_id=user_id)
    )
    for swap in active.filter(Q(target_id=user_id) | Q(accepted_by_id=user_id)):
        swap.status = ShiftSwapRequest.REJECTED if swap.target_id == user_id else ShiftSwapRequest.OPEN
        swap.accepted_by = None
        swap.save()
        transaction.on_commit(partial(personal_notify.notify_swap_released, swap), robust=True)
