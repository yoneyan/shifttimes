"""メンバー個人へのメール・LINE 通知

グループの Slack 通知（``shift.slack``）とは別に、本人が選んだ方法で届ける。
送信に失敗しても画面の操作は止めない方針なので、失敗はログに残して例外は外に出さない。

リクエストの処理中に送るため、人数が増えても通信の回数が増えないよう、
同じ内容をまとめて送る（メールは BCC、LINE は multicast）。
"""

import logging

from django.conf import settings
from django.core.mail import EmailMessage
from django.urls import reverse

from custom_auth import line
from custom_auth.models import LineAccount, NotificationPreference
from shift import slack

logger = logging.getLogger(__name__)

# 1 通のメールに指定できる宛先の数は、メールサーバ側で制限されていることが多い
MAIL_CHUNK_SIZE = 50

DEADLINE = "deadline"
PUBLISHED = "published"
ATTENDANCE = "attendance"


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _send_mails(addresses, subject, body):
    sent = False
    for chunk in _chunks(addresses, MAIL_CHUNK_SIZE):
        try:
            # ほかの人のアドレスが見えないよう BCC で送る
            EmailMessage(
                subject, body, settings.DEFAULT_FROM_EMAIL, bcc=chunk, headers={"To": "undisclosed-recipients:;"}
            ).send()
            sent = True
        except Exception:
            logger.exception("個人通知のメールを送信できませんでした")
    return sent


def send(users, kind, subject, lines):
    """users のうち、kind の通知を受け取る設定の人へ送る。1 人以上に送れたか、送る相手がいなければ True"""
    user_ids = {user.id for user in users if user.is_active}
    if not user_ids:
        return True
    preferences = {pref.user_id: pref for pref in NotificationPreference.objects.filter(user_id__in=user_ids)}
    recipients = [
        (user, preferences.get(user.id) or NotificationPreference(user=user))
        for user in {user.id: user for user in users if user.id in user_ids}.values()
    ]
    recipients = [(user, pref) for user, pref in recipients if getattr(pref, "notify_%s" % kind)]

    addresses = [user.email for user, pref in recipients if pref.email_enabled and user.email]
    line_user_ids = []
    if line.messaging_enabled():
        line_user_ids = list(
            LineAccount.objects.filter(
                user_id__in=[user.id for user, pref in recipients if pref.line_enabled]
            ).values_list("line_user_id", flat=True)
        )
    if not addresses and not line_user_ids:
        return True

    settings_url = slack._absolute_url(reverse("custom_auth:notifications"))
    body = "\n".join(lines)
    mail_sent = _send_mails(addresses, subject, "%s\n\n通知の設定: %s" % (body, settings_url))
    line_sent = line.multicast(line_user_ids, "%s\n%s" % (subject, body))
    return mail_sent or line_sent


def notify_deadline_reminder(group, deadline, days_left):
    """シフト希望が未提出の人へ、提出期限が近いことを知らせる"""
    return send(
        slack.unsubmitted_members(group, deadline.period_start, deadline.period_end),
        DEADLINE,
        "[%s] シフト希望の提出期限が近づいています" % group.name_jp,
        [
            slack._period_line(deadline.period_start, deadline.period_end, deadline.deadline_date),
            "本日が提出期限です。" if days_left <= 0 else "提出期限まであと%d日です。" % days_left,
            "入力はこちら: %s" % slack.shift_entry_url(group),
        ],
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
    lines.append("確認はこちら: %s" % slack._absolute_url(path))
    return send(users, ATTENDANCE, "[%s] 勤怠が%s" % (group.name_jp, result), lines)
