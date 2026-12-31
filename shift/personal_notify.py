"""メンバー個人へのメール・LINE 通知

グループの Slack 通知（``shift.slack``）とは別に、本人が選んだ方法で届ける。
送信に失敗しても画面の操作は止めない方針なので、失敗はログに残して例外は外に出さない。

リクエストの処理中に送るため、メールは 1 つの接続を使い回し、LINE は multicast でまとめて送る。
"""

import logging
import smtplib
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.core import mail
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from custom_auth import line
from custom_auth.models import LineAccount, NotificationPreference, User, UserGroup
from shift import slack
from shift.models import ReminderDelivery, ShiftDeadline

logger = logging.getLogger(__name__)

# リマインドの実行がこの時間を過ぎても終わらなければ、途中で落ちたとみなして次の実行に譲る
CLAIM_TIMEOUT = timedelta(hours=1)

# その宛先だけの失敗とみなし、残りの人への送信を続けるエラー
_ADDRESS_ERRORS = (
    smtplib.SMTPRecipientsRefused,
    smtplib.SMTPDataError,
    smtplib.SMTPNotSupportedError,
    ValueError,
)

DEADLINE = "deadline"
PUBLISHED = "published"
ATTENDANCE = "attendance"
SWAP = "swap"

# 送る方法
EMAIL = "email"
LINE = "line"


def _send_mails(addresses, subject, body):
    """メールを 1 人ずつ送り、送れた宛先の集合を返す

    まとめて BCC で送ると、一部の宛先だけをサーバに断られても分からない。1 つの接続を使い回し、
    つながらないときは全員を待たずにあきらめる。
    """
    sent = set()
    if not addresses:
        return sent
    try:
        connection = mail.mailers.default
        connection.open()
    except Exception:
        logger.exception("個人通知のメールサーバに接続できませんでした")
        return sent
    try:
        for address in addresses:
            try:
                message = mail.EmailMessage(subject, body, settings.DEFAULT_FROM_EMAIL, [address])
                if connection.send_messages([message]):
                    sent.add(address)
            except _ADDRESS_ERRORS:
                logger.exception("個人通知のメールを送信できない宛先がありました")
            except Exception:
                # 通信そのものの失敗。残りの人数ぶんタイムアウトを待たないよう、ここで打ち切る
                logger.exception("個人通知のメールの送信を中断しました")
                break
    finally:
        try:
            connection.close()
        except Exception:
            logger.exception("メールサーバとの接続を閉じられませんでした")
    return sent


@dataclass
class Result:
    """送信の結果。どちらも (ユーザ ID, 方法) の集合"""

    sent: set = field(default_factory=set)
    failed: set = field(default_factory=set)


def send(users, kind, subject, lines, exclude=frozenset()):
    """users のうち、kind の通知を受け取る設定の人へ送る

    exclude には、すでに送れた (ユーザ ID, 方法) を渡す（失敗したぶんだけを送り直すとき）。
    """
    users = {user.id: user for user in users if user.is_active}
    preferences = {pref.user_id: pref for pref in NotificationPreference.objects.filter(user_id__in=users)}
    targets = {}
    for user in users.values():
        preference = preferences.get(user.id) or NotificationPreference(user=user)
        if getattr(preference, "notify_%s" % kind):
            targets[user.id] = preference

    addresses = {
        user_id: users[user_id].email
        for user_id, preference in targets.items()
        if preference.email_enabled and users[user_id].email and (user_id, EMAIL) not in exclude
    }
    line_user_ids = {}
    if line.messaging_enabled():
        line_user_ids = {
            user_id: line_user_id
            for user_id, line_user_id in LineAccount.objects.filter(
                user_id__in=[user_id for user_id, preference in targets.items() if preference.line_enabled]
            ).values_list("user_id", "line_user_id")
            if (user_id, LINE) not in exclude
        }

    result = Result()
    if not addresses and not line_user_ids:
        return result
    body = "\n".join(lines)
    settings_url = slack._absolute_url(reverse("custom_auth:notifications"))
    sent_addresses = _send_mails(list(addresses.values()), subject, "%s\n\n通知の設定: %s" % (body, settings_url))
    sent_line_ids = line.multicast(list(line_user_ids.values()), "%s\n%s" % (subject, body))
    for channel, destinations, sent in ((EMAIL, addresses, sent_addresses), (LINE, line_user_ids, sent_line_ids)):
        for user_id, destination in destinations.items():
            (result.sent if destination in sent else result.failed).add((user_id, channel))
    return result


def _claim_reminder(deadline):
    """この期限のリマインドを送る権利を取り、その印（日時）を返す

    ほかの実行が送っている途中か、送信済みか、読み込んだあとに日付が変わっていれば None。
    """
    now = timezone.now()
    claimed = (
        ShiftDeadline.objects.filter(
            pk=deadline.pk,
            period_end=deadline.period_end,
            deadline_date=deadline.deadline_date,
            personal_reminder_sent_at__isnull=True,
        )
        .filter(Q(personal_reminder_claimed_at__isnull=True) | Q(personal_reminder_claimed_at__lt=now - CLAIM_TIMEOUT))
        .update(personal_reminder_claimed_at=now)
    )
    return now if claimed else None


def _finish_reminder(deadline, claim, result):
    """送信の結果を記録する。全員に送れていれば期限を送信済みにして True

    送っているあいだに日付が変わると印が消えるので、そのときは古い日付の結果を記録しない。
    """
    with transaction.atomic():
        current = (
            ShiftDeadline.objects.select_for_update().filter(pk=deadline.pk, personal_reminder_claimed_at=claim).first()
        )
        if current is None:
            return False
        # 送っているあいだに完全削除された人がいても、ほかの人の記録まで失敗させない
        user_ids = set(User.objects.filter(id__in={user_id for user_id, _ in result.sent}).values_list("id", flat=True))
        ReminderDelivery.objects.bulk_create(
            [
                ReminderDelivery(deadline=current, user_id=user_id, channel=channel)
                for user_id, channel in result.sent
                if user_id in user_ids
            ],
            ignore_conflicts=True,
        )
        current.personal_reminder_claimed_at = None
        if not result.failed:
            current.personal_reminder_sent_at = timezone.now()
        current.save(update_fields=["personal_reminder_claimed_at", "personal_reminder_sent_at", "updated_at"])
    return not result.failed


def notify_deadline_reminder(group, deadline, days_left):
    """シフト希望が未提出の人へ、提出期限が近いことを知らせる。全員に送れたら送信済みにして True

    一部の人に送れなかったときは、次に呼ばれたときに送れなかった人だけへ送り直す。
    同時に呼ばれても二重に送らないよう、送る前に期限ごとの権利を取る。送信中は DB をロックしない。
    """
    claim = _claim_reminder(deadline)
    if claim is None:
        return False
    try:
        # 直前の実行が送れたぶんを見落とさないよう、権利を取ってから読む
        delivered = set(ReminderDelivery.objects.filter(deadline=deadline).values_list("user_id", "channel"))
        result = send(
            slack.unsubmitted_members(group, deadline.period_start, deadline.period_end),
            DEADLINE,
            "[%s] シフト希望の提出期限が近づいています" % group.name_jp,
            [
                slack._period_line(deadline.period_start, deadline.period_end, deadline.deadline_date),
                "本日が提出期限です。" if days_left <= 0 else "提出期限まであと%d日です。" % days_left,
                "入力はこちら: %s" % slack.shift_entry_url(group),
            ],
            exclude=delivered,
        )
        return _finish_reminder(deadline, claim, result)
    finally:
        ShiftDeadline.objects.filter(pk=deadline.pk, personal_reminder_claimed_at=claim).update(
            personal_reminder_claimed_at=None
        )


def notify_shift_published(group, users, month):
    """確定シフトが公開されたことを、シフトに入っている人へ知らせる"""
    path = "%s?month=%s" % (reverse("shift:assignment_member", args=[group.id]), month.strftime("%Y-%m"))
    return send(
        users,
        PUBLISHED,
        "[%s] 確定シフトが公開されました" % group.name_jp,
        [
            "%s年%s月のあなたのシフトが公開されました。" % (month.year, month.month),
            "確認はこちら: %s" % slack._absolute_url(path),
        ],
    )


def notify_attendance_reviewed(group, users, month, approved, note=""):
    """勤怠が承認・差し戻しされたことを本人へ知らせる"""
    path = "%s?month=%s" % (reverse("shift:attendance", args=[group.id]), month.strftime("%Y-%m"))
    result = "承認されました" if approved else "差し戻されました"
    lines = ["%s年%s月の勤怠が%s。" % (month.year, month.month, result)]
    if note:
        lines.append("理由: %s" % note)
    subject = "[%s] 勤怠が%s" % (group.name_jp, result)
    # グループを抜けた人は勤怠の画面を開けないので、リンクを付けない
    member_ids = set(UserGroup.objects.filter(group=group, user__in=users).values_list("user_id", flat=True))
    send([user for user in users if user.id not in member_ids], ATTENDANCE, subject, lines)
    lines = [*lines, "確認はこちら: %s" % slack._absolute_url(path)]
    return send([user for user in users if user.id in member_ids], ATTENDANCE, subject, lines)


def _send_swap(swap, users, title, lines=()):
    assignment = swap.assignment
    if assignment.is_published and assignment.group_id == swap.group_id:
        shift = "%s %s" % (assignment.work_date.strftime("%Y/%m/%d"), assignment.time_slot.display_label)
    else:
        # 申請したあとで未公開に戻されたシフトの内容は、メンバーに知らせない
        shift = "（公開されていません）"
    return send(
        users,
        SWAP,
        "[%s] %s" % (swap.group.name_jp, title),
        [
            "シフト: %s" % shift,
            "申請した人: %s" % swap.requester.get_display_name(),
            *lines,
            "確認はこちら: %s" % slack._absolute_url(reverse("shift:swap_requests", args=[swap.group_id])),
        ],
    )


def notify_swap_requested(swap):
    """交代を頼まれた人（指名がなければ、ほかのメンバー全員）へ知らせる"""
    if swap.target:
        users = [swap.target]
    else:
        users = User.objects.filter(usergroup__group=swap.group).exclude(id=swap.requester_id).distinct()
    return _send_swap(swap, users, "シフト交代のお願い", ["ひとこと: %s" % swap.note] if swap.note else [])


def notify_swap_accepted(swap):
    """引き受けた人が決まったことを、申請した人と管理者へ知らせる"""
    admins = User.objects.filter(usergroup__group=swap.group, usergroup__is_admin=True).distinct()
    return _send_swap(
        swap,
        [swap.requester, *admins],
        "シフト交代の承認待ち",
        ["引き受けた人: %s" % swap.accepted_by.get_display_name()],
    )


def notify_swap_closed(swap, result, lines=()):
    """承認・却下・取り下げなどの結果を、申請した人と相手へ知らせる"""
    users = [user for user in (swap.requester, swap.accepted_by or swap.target) if user]
    return _send_swap(swap, users, "シフト交代が%s" % result, lines)


def notify_swap_shift_removed(swap):
    """管理者がシフトの割り当てを外したため、申請も終わったことを知らせる"""
    return notify_swap_closed(swap, "終了しました", ["管理者がシフトの割り当てを外したため、終了しました。"])


def notify_swap_released(swap):
    """相手がグループを抜けたり退会したりしたことを、申請した人へ知らせる"""
    result = "募集中に戻りました" if swap.status == swap.OPEN else "終了しました"
    lines = ["相手がグループを抜けたため、%s。" % result]
    if swap.status != swap.OPEN:
        lines.append("交代が必要なときは、もう一度申請してください。")
    return _send_swap(swap, [swap.requester], "シフト交代が%s" % result, lines)
