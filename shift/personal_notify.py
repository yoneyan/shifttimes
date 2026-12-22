"""メンバー個人へのメール・LINE 通知

グループの Slack 通知（``shift.slack``）とは別に、本人が選んだ方法で届ける。
送信に失敗しても画面の操作は止めない方針なので、失敗はログに残して例外は外に出さない。

リクエストの処理中に送るため、人数が増えても通信の回数が増えないよう、
同じ内容をまとめて送る（メールは BCC、LINE は multicast）。
"""

import logging
from dataclasses import dataclass, field

from django.conf import settings
from django.core.mail import EmailMessage
from django.urls import reverse

from custom_auth import line
from custom_auth.models import LineAccount, NotificationPreference, User
from shift import slack
from shift.models import ReminderDelivery

logger = logging.getLogger(__name__)

# 1 通のメールに指定できる宛先の数は、メールサーバ側で制限されていることが多い
MAIL_CHUNK_SIZE = 50

DEADLINE = "deadline"
PUBLISHED = "published"
ATTENDANCE = "attendance"
SWAP = "swap"

# 送る方法
EMAIL = "email"
LINE = "line"


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _send_mails(addresses, subject, body):
    """メールを送り、送れた宛先の集合を返す"""
    sent = set()
    for chunk in _chunks(addresses, MAIL_CHUNK_SIZE):
        try:
            # ほかの人のアドレスが見えないよう BCC で送る
            EmailMessage(
                subject, body, settings.DEFAULT_FROM_EMAIL, bcc=chunk, headers={"To": "undisclosed-recipients:;"}
            ).send()
            sent.update(chunk)
        except Exception:
            logger.exception("個人通知のメールを送信できませんでした")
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


def notify_deadline_reminder(group, deadline, days_left):
    """シフト希望が未提出の人へ、提出期限が近いことを知らせる。全員に送れたら True

    一部の人に送れなかったときは、次に呼ばれたときに送れなかった人だけへ送り直す。
    """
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
    ReminderDelivery.objects.bulk_create(
        [ReminderDelivery(deadline=deadline, user_id=user_id, channel=channel) for user_id, channel in result.sent],
        ignore_conflicts=True,
    )
    return not result.failed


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
    lines.append("確認はこちら: %s" % slack._absolute_url(path))
    return send(users, ATTENDANCE, "[%s] 勤怠が%s" % (group.name_jp, result), lines)


def _send_swap(swap, users, title, lines=()):
    assignment = swap.assignment
    return send(
        users,
        SWAP,
        "[%s] %s" % (swap.group.name_jp, title),
        [
            "シフト: %s %s" % (assignment.work_date.strftime("%Y/%m/%d"), assignment.time_slot.display_label),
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


def notify_swap_closed(swap, result):
    """承認・却下・取り下げなどの結果を、申請した人と相手へ知らせる"""
    users = [user for user in (swap.requester, swap.accepted_by or swap.target) if user]
    return _send_swap(swap, users, "シフト交代が%s" % result)
