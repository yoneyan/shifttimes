"""確定シフトの iCal（RFC 5545）形式での配信

カレンダーアプリはログインできないので、推測できないトークンを含む URL で本人を見分ける。
"""

import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from custom_auth.models import Group
from shift import features
from shift.models import CalendarFeed, ShiftAssignment

# 過去のシフトは、この日数ぶんだけ配信する
PAST_DAYS = 90
_MAX_LINE_OCTETS = 75


def issue(user):
    """配信 URL を発行する。すでにあれば作り直し、前の URL は使えなくなる"""
    return CalendarFeed.objects.update_or_create(
        user=user, defaults={"token": secrets.token_urlsafe(32), "created_at": timezone.now()}
    )[0]


def available_group_ids(user):
    """カレンダー連携が有効な、所属グループの id 集合"""
    groups = Group.objects.filter(usergroup__user=user, status=1)
    return features.enabled_group_ids(groups, features.ICAL)


def _escape(text):
    text = text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return text.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


def _fold(line):
    """1 行を 75 オクテット以内に折り返す（文字の途中では切らない）"""
    parts = [""]
    size = 0
    for char in line:
        length = len(char.encode())
        if size + length > _MAX_LINE_OCTETS:
            parts.append(" ")
            size = 1
        parts[-1] += char
        size += length
    return "\r\n".join(parts)


def _utc(value):
    """USE_TZ=False なので、保存されている時刻は TIME_ZONE の時刻として扱う"""
    return value.replace(tzinfo=ZoneInfo(settings.TIME_ZONE)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def build(user):
    """本人の公開済みの確定シフトを iCal の文字列にする"""
    assignments = (
        ShiftAssignment.objects.filter(
            group__in=available_group_ids(user),
            user=user,
            is_published=True,
            work_date__gte=timezone.now().date() - timedelta(days=PAST_DAYS),
        )
        .select_related("group", "time_slot")
        .order_by("work_date", "time_slot__start_time", "id")
    )
    host = urlsplit(settings.SITE_URL).hostname or "localhost"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ShiftTimes//Shift Calendar//JA",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:%s" % _escape("%s 確定シフト" % settings.SITE_NAME),
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
    ]
    for assignment in assignments:
        slot = assignment.time_slot
        lines += [
            "BEGIN:VEVENT",
            "UID:shift-%d@%s" % (assignment.id, host),
            "DTSTAMP:%s" % _utc(assignment.updated_at),
            "DTSTART:%s" % _utc(datetime.combine(assignment.work_date, slot.start_time)),
            "DTEND:%s" % _utc(datetime.combine(assignment.work_date, slot.end_time)),
            "SUMMARY:%s" % _escape("%s %s" % (assignment.group.name_jp, slot.name)),
        ]
        if assignment.note:
            lines.append("DESCRIPTION:%s" % _escape(assignment.note))
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "".join("%s\r\n" % _fold(line) for line in lines)
