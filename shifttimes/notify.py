from contextlib import contextmanager
from contextvars import ContextVar

from django.conf import settings
from slack_sdk import WebhookClient

from shifttimes.utils import get_admin_history_url, get_admin_url

# 監査ログとして Slack に流すと漏えいにつながる値（パスワードハッシュ・TOTP シークレット・Webhook URL など）
_SENSITIVE_FIELD_NAMES = {"password", "secret", "token", "webhook_url"}
_MASKED_VALUE = "********"


def _display_value(field_name, value):
    if field_name in _SENSITIVE_FIELD_NAMES and value:
        return _MASKED_VALUE
    return value


_muted = ContextVar("notify_muted", default=False)


@contextmanager
def muted():
    """この中では運営向けの通知を送らない（個人情報を消す処理で、消す内容を通知に残さないため）"""
    token = _muted.set(True)
    try:
        yield
    finally:
        _muted.reset(token)


def _get_webhook_client():
    if _muted.get():
        return None
    webhook_url = getattr(settings, "SLACK_WEBHOOK_URL_LOG", "")
    if not webhook_url:
        return None
    return WebhookClient(webhook_url)


def notify_delete_db(model_name: str, instance):
    client = _get_webhook_client()
    if client is None:
        return

    admin_history_url = get_admin_history_url(instance)

    message = f"レコードが削除されました:\n{instance}"
    client.send(
        attachments=[
            {
                "color": "danger",
                "title": "[%s]" % f"{model_name}",
                "text": f"{message}\n管理画面(履歴): {admin_history_url}",
            }
        ],
    )


def notify_account_erased(user_id):
    client = _get_webhook_client()
    if client is None:
        return
    client.send(text="アカウントを完全に削除しました (ユーザ ID: %d)" % user_id)


def notify_insert_db(model_name: str, instance):
    client = _get_webhook_client()
    if client is None:
        return

    field_details = []
    for field in instance._meta.fields:
        field_name = field.verbose_name
        field_value = _display_value(field.name, getattr(instance, field.name))
        field_details.append(f"{field_name}: {field_value}")

    admin_url = get_admin_url(instance)
    admin_history_url = get_admin_history_url(instance)

    detailed_info = "\n".join(field_details)
    message = f"新しいレコードが登録されました:\n{detailed_info}"
    client.send(
        attachments=[
            {
                "color": "good",
                "title": "[%s]" % f"{model_name}",
                "text": f"{message}\n管理画面: {admin_url}\n管理画面(履歴): {admin_history_url}",
            }
        ],
    )


def notify_update_db(model_name: str, instance):
    client = _get_webhook_client()
    if client is None:
        return

    admin_url = get_admin_url(instance)
    admin_history_url = get_admin_history_url(instance)

    history = instance.history.all()
    if history.count() < 2:
        return  # 履歴が2つ未満の場合は差分がないため、何もしない

    latest = history.first()  # 最新の履歴
    previous = history[1]  # 直前の履歴

    changes = []

    # フィールドごとの差分を確認
    for field in instance._meta.fields:
        field_name = field.name
        old_value = getattr(previous, field_name, None)
        new_value = getattr(latest, field_name, None)

        if old_value != new_value:
            old_value = _display_value(field_name, old_value)
            new_value = _display_value(field_name, new_value)
            changes.append(f"{field_name}: {old_value} -> {new_value}")

    if changes:
        message = f"モデル '{instance}' の以下のフィールドが変更されました:\n" + "\n".join(changes)
        client.send(
            attachments=[
                {
                    "color": "good",
                    "title": "[%s]" % f"{model_name}",
                    "text": f"{message}\n管理画面: {admin_url}\n管理画面(履歴): {admin_history_url}",
                }
            ],
        )


def notice_payment(metadata_type="", event_type="", data=None):
    client = _get_webhook_client()
    if client is None:
        return

    client.send(
        text="[%s(%s)] %s-%s [%d円(/%s)]"
        % (metadata_type, event_type, data["id"], data["name"], data["plan_amount"], data["plan_interval"]),
        attachments=[
            {
                "color": get_color(event_type),
                "title": "[%s(%s)] %s-%s" % (metadata_type, event_type, data["id"], data["name"]),
                "text": "%s-%s\namount: %d(%s)\nstatus: %s"
                % (data["start"], data["end"], data["plan_amount"], data["plan_interval"], data["status"]),
            }
        ],
    )


def get_color(status):
    match status:
        case "customer.subscription.created":
            return "warning"
        case "customer.subscription.updated":
            return "good"
        case "customer.subscription.deleted":
            return "danger"
