"""予約日を過ぎたアカウントを完全に削除する

cron などから1日1回呼ぶことを想定している。

    uv run python manage.py delete_scheduled_accounts
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from custom_auth import account_deletion
from custom_auth.models import AccountDeletion


class Command(BaseCommand):
    help = "予約日を過ぎたアカウントを完全に削除する"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="削除せずに対象だけを表示する")

    def handle(self, *args, **options):
        due = AccountDeletion.objects.filter(scheduled_for__lte=timezone.now().date()).order_by("scheduled_for", "id")
        deleted = 0
        # ログに個人情報を残さないよう、表示するのは ID だけにする
        for deletion_id, user_id in list(due.values_list("id", "user_id")):
            if options["dry_run"]:
                self.stdout.write("[dry-run] ユーザ ID %d" % user_id)
                continue
            try:
                if account_deletion.run_scheduled(deletion_id) is not None:
                    deleted += 1
            except account_deletion.AccountDeletionError as err:
                self.stderr.write("削除できませんでした: ユーザ ID %d (%s)" % (user_id, err))
        self.stdout.write("%d件のアカウントを削除しました。" % deleted)
