"""シフト希望の提出期限が近いことを、グループの Slack と未提出のメンバー個人へ知らせる

cron などから1日1回呼ぶことを想定している。1つの提出期限につき1回だけ送り、
送信済みかどうかは ``ShiftDeadline`` の
``reminder_sent_at``（Slack）と ``personal_reminder_sent_at``（個人）で判定する。

    uv run python manage.py send_shift_reminders
"""

from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from shift import personal_notify, slack
from shift.models import ShiftDeadline, SlackNotificationSetting

ACTIVE_GROUP_STATUS = 1


class Command(BaseCommand):
    help = "提出期限が近いシフトのリマインドを Slack と個人のメール・LINE へ送る"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="送信せずに対象だけを表示する",
        )
        parser.add_argument(
            "--group-id",
            type=int,
            default=None,
            help="特定のグループだけを対象にする",
        )

    def handle(self, *args, **options):
        today = timezone.now().date()
        deadlines = (
            ShiftDeadline.objects.filter(group__status=ACTIVE_GROUP_STATUS, deadline_date__gte=today)
            .filter(Q(reminder_sent_at__isnull=True) | Q(personal_reminder_sent_at__isnull=True))
            .select_related("group")
            .order_by("group__name", "deadline_date")
        )
        if options["group_id"] is not None:
            deadlines = deadlines.filter(group_id=options["group_id"])

        settings_by_group = {setting.group_id: setting for setting in SlackNotificationSetting.objects.all()}
        self.sent_count = 0
        for deadline in deadlines:
            # 何日前に送るかは、Slack を使っていないグループでも Slack 通知設定の値に従う
            setting = settings_by_group.get(deadline.group_id) or SlackNotificationSetting(group=deadline.group)
            days_left = (deadline.deadline_date - today).days
            if days_left > setting.reminder_days_before:
                continue
            label = "%s（期限 %s / あと%d日）" % (deadline.group.name_jp, deadline.deadline_date, days_left)

            if deadline.reminder_sent_at is None and setting.is_ready and setting.notify_deadline_reminder:
                self._remind(
                    deadline,
                    "reminder_sent_at",
                    "Slack: %s" % label,
                    options["dry_run"],
                    lambda deadline=deadline, setting=setting: slack.notify_deadline_reminder(
                        deadline.group, deadline, setting=setting
                    )[0],
                )
            if deadline.personal_reminder_sent_at is None:
                self._remind(
                    deadline,
                    None,  # 送信済みの記録は notify_deadline_reminder が行う
                    "個人: %s" % label,
                    options["dry_run"],
                    lambda deadline=deadline, days_left=days_left: personal_notify.notify_deadline_reminder(
                        deadline.group, deadline, days_left
                    ),
                )

        if options["dry_run"]:
            self.stdout.write("dry-run のため送信していません。")
        else:
            self.stdout.write("%d件のリマインドを送信しました。" % self.sent_count)

    def _remind(self, deadline, sent_field, label, dry_run, send):
        if dry_run:
            self.stdout.write("[dry-run] %s" % label)
            return
        if not send():
            self.stderr.write("送信できませんでした: %s" % label)
            return
        if sent_field:
            setattr(deadline, sent_field, timezone.now())
            deadline.save(update_fields=[sent_field, "updated_at"])
        self.sent_count += 1
        self.stdout.write(self.style.SUCCESS("送信しました: %s" % label))
