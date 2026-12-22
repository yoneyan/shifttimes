"""残業時間と深夜勤務の集計

* 残業: 1 日 8 時間を超えた実働と、1 週間（日曜始まり）40 時間を超えた実働。
  1 日の超過として数えたぶんは、週の超過には数えない
* 深夜: 22:00〜翌 5:00 の勤務。休憩をとった時刻は記録していないので、休憩は深夜以外に
  とったものとして数える（実働時間は超えない）

日をまたぐ勤務は、出勤した日の勤務としてまとめて数える。割増賃金は計算しない。
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta

from shift.models import AttendanceRecord, minutes_to_hhmm

DAILY_LIMIT_MINUTES = 8 * 60
WEEKLY_LIMIT_MINUTES = 40 * 60

# 勤務日の 0:00 を起点にした深夜の時間帯（分）。退勤は翌日ぶんとして 48:00 近くまでありうる
_NIGHT_SPANS = ((0, 5 * 60), (22 * 60, 29 * 60), (46 * 60, 48 * 60))


@dataclass
class Overtime:
    overtime_minutes: int = 0
    night_minutes: int = 0

    @property
    def overtime_display(self):
        return minutes_to_hhmm(self.overtime_minutes)

    @property
    def night_display(self):
        return minutes_to_hhmm(self.night_minutes)


def week_start(day):
    """その日を含む週の日曜日"""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def night_minutes(record):
    """勤怠 1 件の深夜の勤務時間（分）。出勤・退勤が揃っていなければ 0"""
    worked = record.worked_minutes
    if not worked:
        return 0
    start, end = record.minute_range
    overlap = sum(max(min(end, night_end) - max(start, night_start), 0) for night_start, night_end in _NIGHT_SPANS)
    return min(overlap, worked)


def summarize(records, month_from, month_to):
    """メンバーごとの残業・深夜を {ユーザ ID: Overtime} で返す

    週 40 時間の判定に必要なので、records には月初を含む週の日曜日からの勤怠を渡す。
    結果に数えるのは month_from〜month_to のぶんだけ。
    """
    daily = defaultdict(int)
    totals = defaultdict(Overtime)
    for record in records:
        daily[(record.user_id, record.work_date)] += record.worked_minutes or 0
        if month_from <= record.work_date <= month_to:
            totals[record.user_id].night_minutes += night_minutes(record)

    weekly = defaultdict(int)
    for user_id, day in sorted(daily):
        worked = daily[(user_id, day)]
        regular = min(worked, DAILY_LIMIT_MINUTES)
        week = (user_id, week_start(day))
        before = max(weekly[week] - WEEKLY_LIMIT_MINUTES, 0)
        weekly[week] += regular
        over_week = max(weekly[week] - WEEKLY_LIMIT_MINUTES, 0) - before
        if month_from <= day <= month_to:
            totals[user_id].overtime_minutes += worked - regular + over_week
    return totals


def summarize_group(group, month_from, month_to, user=None):
    """グループの 1 か月ぶんの残業・深夜を集計する（user を渡すとその人だけ）"""
    records = AttendanceRecord.objects.filter(
        group=group, work_date__gte=week_start(month_from), work_date__lte=month_to
    )
    if user is not None:
        records = records.filter(user=user)
    return summarize(records, month_from, month_to)
