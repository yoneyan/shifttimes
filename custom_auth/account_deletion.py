"""アカウントの完全削除（退会）

``erase_user`` がユーザと関連データを消す。ユーザの行を消すと勤怠・シフトなどは CASCADE で
消えるが、simple_history の履歴テーブルと管理画面の操作ログには名前やメールアドレスが残るため、
あわせて消す。モデルを足しても漏れないよう、対象はユーザへの外部キーを持つモデルから自動で集める。
"""

import json
import logging
import re
from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.mail import send_mail
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from custom_auth.models import AccountDeletion, Group, User, UserGroup
from shift import swap
from shifttimes import notify

logger = logging.getLogger(__name__)

GRACE_DAYS = 30
ERASED_NAME = "削除されたユーザー"


class AccountDeletionError(Exception):
    """削除できないときのエラー（メッセージは画面にそのまま出す）"""


def _user_fields(model):
    """モデルが持つ、ユーザへの外部キー"""
    return [
        field.name
        for field in model._meta.local_fields
        if field.related_model is User and (field.many_to_one or field.one_to_one)
    ]


def _user_rows():
    """本人のデータを持つ (モデル, 本人を指すフィールド名) を返す

    履歴テーブルは親モデルと組で扱うので除く。操作者を記録しているだけの
    外部キー（SET_NULL）も本人のデータではないので除く。
    """
    yield User, "pk"
    for model in apps.get_models():
        if hasattr(model, "instance_type"):  # simple_history の履歴モデル
            continue
        for name in _user_fields(model):
            if model._meta.get_field(name).remote_field.on_delete.__name__ == "CASCADE":
                yield model, name


def _history_model(model):
    manager_name = getattr(model._meta, "simple_history_manager_attribute", None)
    return getattr(model, manager_name).model if manager_name else None


def _clear_actor_from_histories(user_id):
    """ほかの人の記録の履歴に残る、操作者としての本人の ID を消す（履歴そのものは残す）

    履歴の外部キーには SET_NULL が効かないので、ここで空にする。
    """
    for model in apps.get_models():
        history = _history_model(model)
        if history is None:
            continue
        for name in _user_fields(model):
            if model._meta.get_field(name).remote_field.on_delete.__name__ == "SET_NULL":
                history.objects.filter(**{name: user_id}).update(**{name: None})


def _known_usernames(user):
    """本人が使ってきたユーザ名（今は別の人が使っているものを除く）"""
    names = {user.username, *User.history.filter(id=user.pk).values_list("username", flat=True)}
    return names - set(User.objects.filter(username__in=names).exclude(pk=user.pk).values_list("username", flat=True))


def _erase_logs_by_name(model, usernames):
    """履歴を持たないモデルの操作ログを、表示名に含まれるユーザ名で消す

    先に削除された行（無効にした認証アプリなど）は、本人のものだったかを ID からたどれない。
    これらのモデルの ``__str__`` は「7[ユーザ名]」「ユーザ名: …」の形なので、それに合わせて探す。
    """
    logs = LogEntry.objects.filter(content_type=ContentType.objects.get_for_model(model))
    for username in usernames:
        pattern = re.compile(r"(^|\[)%s($|\]|: )" % re.escape(username))
        matched = logs.filter(object_repr__contains=username).values_list("pk", "object_repr")
        logs.filter(pk__in=[pk for pk, object_repr in matched if pattern.search(object_repr)]).delete()


def _membership_labels(user_id, usernames):
    """入っていたことのあるグループごとの、所属の表示名（``UserGroup.__str__``）を返す"""
    group_ids = set(UserGroup.objects.filter(user=user_id).values_list("group_id", flat=True))
    group_ids.update(UserGroup.history.filter(user=user_id).values_list("group_id", flat=True))
    labels = {}
    for group_id in group_ids:
        group_names = set(Group.objects.filter(id=group_id).values_list("name", flat=True))
        group_names.update(Group.history.filter(id=group_id).values_list("name", flat=True))
        labels[group_id] = {"%s-%s" % (username, name) for username in usernames for name in group_names}
    return labels


def _anonymize_group_logs(labels_by_group):
    """グループの操作ログのうち、所属の追加・変更・削除の記録にある名前を伏せる

    所属はグループの編集画面の中で変更するので、名前は親のグループのログに入る。
    ほかの変更も同じログに入っているため、ログは消さずに名前だけを置き換える。
    """
    content_type = ContentType.objects.get_for_model(Group)
    for group_id, labels in labels_by_group.items():
        for log in LogEntry.objects.filter(content_type=content_type, object_id=str(group_id)):
            try:
                messages = json.loads(log.change_message)
            except ValueError:
                continue
            changed = False
            for message in messages if isinstance(messages, list) else []:
                for detail in message.values():
                    if isinstance(detail, dict) and detail.get("object") in labels:
                        detail["object"] = ERASED_NAME
                        changed = True
            if changed:
                log.change_message = json.dumps(messages)
                log.save(update_fields=["change_message"])


def _release_swap_requests(user):
    """本人が引き受けていたほかの人の交代の申請は、一緒に消さずに募集中へ戻す"""
    group_ids = list(user.usergroup_set.values_list("group_id", flat=True))
    # 交代の手続きと同じく、先に所属をロックする（_lock() を通らない管理画面からの削除のため）
    list(UserGroup.objects.select_for_update().filter(group_id__in=group_ids).order_by("id"))
    for group_id in group_ids:
        swap.release_member(group_id, user.id)


def _erase(user):
    user_id = user.pk
    _release_swap_requests(user)
    usernames = _known_usernames(user)
    membership_labels = _membership_labels(user_id, usernames)
    targets = []
    for model, name in _user_rows():
        ids = set(model._base_manager.filter(**{name: user_id}).values_list("pk", flat=True))
        history = _history_model(model)
        history_name = model._meta.pk.name if name == "pk" else name
        if history:
            # すでに削除済みの行も、履歴に残っていれば操作ログの対象に含める
            ids.update(history.objects.filter(**{history_name: user_id}).values_list(model._meta.pk.name, flat=True))
        targets.append((model, history, history_name, ids))

    # 運営向けの Slack 通知は名前やメールアドレスを含むので、削除中は送らない
    with notify.muted():
        user.delete()

    _clear_actor_from_histories(user_id)
    _anonymize_group_logs(membership_labels)
    # 削除そのものも履歴に記録されるため、履歴は必ずユーザを消したあとに消す
    for model, history, history_name, ids in targets:
        if history:
            history.objects.filter(**{history_name: user_id}).delete()
        else:
            _erase_logs_by_name(model, usernames)
        content_type = ContentType.objects.get_for_model(model)
        ids = [str(pk) for pk in ids]
        for start in range(0, len(ids), 500):
            LogEntry.objects.filter(content_type=content_type, object_id__in=ids[start : start + 500]).delete()


def erase_user(user):
    """ユーザと関連データを確認なしで完全に消す（管理画面からの削除にも使う）"""
    user_id = user.pk
    with transaction.atomic():
        _erase(user)
        transaction.on_commit(lambda: notify.notify_account_erased(user_id), robust=True)


def sole_admin_groups(user):
    """このユーザを消すと管理者がいなくなるグループ"""
    return [
        membership.group
        for membership in UserGroup.objects.filter(user=user, is_admin=True).select_related("group")
        if not UserGroup.objects.filter(group=membership.group, is_admin=True).exclude(user=user).exists()
    ]


def blocking_reason(user, group=None):
    """削除できない理由（削除できるなら空文字）。group は管理者が削除するときのそのグループ"""
    if user.is_staff:
        return "システム管理者のアカウントは、この画面からは削除できません。"
    if group is not None and UserGroup.objects.filter(user=user).exclude(group=group).exists():
        return "他のグループにも所属しているため、完全削除できません。このグループから外すことはできます。"
    groups = sole_admin_groups(user)
    if groups:
        return (
            "次のグループの唯一の管理者のため、削除できません。先に他のメンバーを管理者にしてください"
            "（他にメンバーがいない場合は %s へご連絡ください）: %s"
            % (settings.CONTACT_EMAIL, "、".join(group.name_jp or group.name for group in groups))
        )
    return ""


def _lock(user_id, group=None, actor=None):
    """関係する所属をロックしたうえで、削除してよいかを確かめる（トランザクションの中で呼ぶ）"""
    group_ids = list(UserGroup.objects.filter(user_id=user_id).values_list("group_id", flat=True))
    memberships = list(UserGroup.objects.select_for_update().filter(group_id__in=group_ids).order_by("id"))
    user = User.objects.select_for_update().filter(pk=user_id).first()
    if user is None:
        raise AccountDeletionError("対象のユーザが見つかりません。")
    if group is not None:
        # 予約したあとにグループから抜けた人を、元のグループの予約で消さない
        in_group = [m for m in memberships if m.group_id == group.id]
        if actor is not None and not any(m.user_id == actor.id and m.is_admin for m in in_group):
            raise AccountDeletionError("このグループの管理者権限がありません。")
        if not any(m.user_id == user_id for m in in_group):
            raise AccountDeletionError("対象のメンバーが見つかりません。")
    reason = blocking_reason(user, group)
    if reason:
        raise AccountDeletionError(reason)
    return user


def _send_mail(subject, body, recipients):
    """メールが送れなくても削除の手続きは止めない"""
    for recipient in recipients:
        try:
            send_mail("%s %s" % (settings.SITE_TITLE, subject), body, settings.DEFAULT_FROM_EMAIL, [recipient])
        except Exception:
            logger.exception("アカウント削除のメールを送信できませんでした")


def _group_admin_emails(user):
    group_ids = UserGroup.objects.filter(user=user).values("group_id")
    return sorted(
        set(
            UserGroup.objects.filter(group_id__in=group_ids, is_admin=True, user__is_active=True)
            .exclude(user=user)
            .values_list("user__email", flat=True)
        )
    )


def delete_now(user_id, group=None, actor=None):
    """すぐに完全削除する。group と actor は、グループ管理者がメンバーを削除するときに渡す"""
    with transaction.atomic():
        return _delete_locked(_lock(user_id, group, actor), by_admin=actor is not None)


def _delete_locked(user, by_admin):
    """ロックと確認を済ませたユーザを削除し、完了を知らせる（トランザクションの中で呼ぶ）"""
    email = user.email
    name = user.get_display_name()
    admin_emails = [] if by_admin else _group_admin_emails(user)
    erase_user(user)

    def send():
        _send_mail(
            "アカウントを削除しました",
            "%s 様\n\nアカウントと、登録されていたシフト・勤怠などのデータを完全に削除しました。" % name,
            [email],
        )
        _send_mail(
            "メンバーが退会しました",
            "%s さんが退会し、シフト・勤怠を含むデータが完全に削除されました。" % name,
            admin_emails,
        )

    transaction.on_commit(send, robust=True)
    return name


def schedule(user_id, group=None, actor=None):
    """GRACE_DAYS 日後の完全削除を予約する"""
    with transaction.atomic():
        user = _lock(user_id, group, actor)
        deletion, created = AccountDeletion.objects.get_or_create(
            user=user,
            defaults={"scheduled_for": timezone.now().date() + timedelta(days=GRACE_DAYS), "group": group},
        )
        if not created:
            raise AccountDeletionError("すでに %s に削除する予約があります。" % deletion.scheduled_for)

        name = user.get_display_name()
        email = user.email
        admin_emails = [] if actor else _group_admin_emails(user)
        url = "%s%s" % (settings.SITE_URL.rstrip("/"), reverse("custom_auth:delete_account"))

        def send():
            _send_mail(
                "アカウント削除の予約",
                "%s 様\n\n%s にアカウントと、シフト・勤怠などのデータを完全に削除します。\n"
                "それまでは、ログインして次のページから取り消せます。\n%s" % (name, deletion.scheduled_for, url),
                [email],
            )
            _send_mail(
                "メンバーの退会予定",
                "%s さんが退会を申請しました。%s にシフト・勤怠を含むデータが完全に削除されます。\n"
                "給与計算などで必要な勤怠は、それまでに勤怠集計の CSV で保存してください。"
                % (name, deletion.scheduled_for),
                admin_emails,
            )

        transaction.on_commit(send, robust=True)
    return deletion


def cancel(user_id, group=None, actor=None):
    """予約を取り消す。取り消したら True

    本人はどの予約も取り消せる。管理者（group と actor を渡す）は、自分のグループからの予約だけ。
    """
    with transaction.atomic():
        deletions = AccountDeletion.objects.filter(user_id=user_id)
        if actor is not None:
            # 画面を開いたあとに降格・脱退した人が取り消せないよう、所属をロックして確かめ直す
            is_admin = UserGroup.objects.select_for_update().filter(group=group, user=actor, is_admin=True).exists()
            if not is_admin:
                raise AccountDeletionError("このグループの管理者権限がありません。")
            deletions = deletions.filter(group=group)
        return bool(deletions.delete()[0])


def run_scheduled(deletion_id):
    """予約した削除を実行する。直前に取り消されていれば None を返す"""
    deletion = AccountDeletion.objects.select_related("group").filter(pk=deletion_id).first()
    if deletion is None:
        return None
    with transaction.atomic():
        # 即時削除と同じ 所属 → ユーザ → 予約 の順にロックする（逆順だとデッドロックしうる）
        user = _lock(deletion.user_id, deletion.group)
        due = AccountDeletion.objects.select_for_update().filter(
            pk=deletion_id,
            # ロックを待つあいだに管理画面で別の人の予約に書き換えられていたら、削除しない
            user_id=deletion.user_id,
            group_id=deletion.group_id,
            scheduled_for__lte=timezone.now().date(),
        )
        if not due.exists():
            return None
        return _delete_locked(user, by_admin=deletion.group is not None)
