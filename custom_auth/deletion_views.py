"""退会と、グループ管理者によるメンバーの完全削除の画面"""

from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from custom_auth import account_deletion
from custom_auth.form import AccountDeletionForm
from custom_auth.models import AccountDeletion, UserGroup


@login_required
def delete_account(request):
    """本人の退会（GET は確認画面）"""
    user = request.user
    deletion = AccountDeletion.objects.filter(user=user).first()

    if request.method == "POST" and "cancel" in request.POST:
        if account_deletion.cancel(user.id):
            messages.success(request, "アカウントの削除を取り消しました。")
        return redirect("custom_auth:index")

    form = AccountDeletionForm(request.POST or None, actor=user, target=user)
    error = ""
    if request.method == "POST" and form.is_valid():
        try:
            if form.cleaned_data["timing"] == form.NOW:
                account_deletion.delete_now(user.id)
                logout(request)
                return render(request, "done.html", {"text": "アカウントを完全に削除しました"})
            deletion = account_deletion.schedule(user.id)
            messages.success(request, "%s にアカウントを削除します。それまでは取り消せます。" % deletion.scheduled_for)
            return redirect("custom_auth:delete_account")
        except account_deletion.AccountDeletionError as err:
            error = str(err)

    context = {
        "form": form,
        "deletion": deletion,
        "error": error or account_deletion.blocking_reason(user),
        "blocked": bool(account_deletion.blocking_reason(user)),
        "grace_days": account_deletion.GRACE_DAYS,
    }
    return render(request, "user/delete_account.html", context)


@login_required
def delete_member(request, group_id, membership_id):
    """グループ管理者がメンバーのアカウントを完全に削除する（GET は確認画面）"""
    user_group = UserGroup.objects.filter(user=request.user, group_id=group_id).select_related("group").first()
    if not user_group or not user_group.is_admin:
        return render(request, "error.html", {"text": "このグループの管理者権限がありません"})
    group = user_group.group
    target = UserGroup.objects.filter(id=membership_id, group=group).select_related("user").first()
    if target is None:
        return render(request, "error.html", {"text": "対象のメンバーが見つかりません"})
    if target.user_id == request.user.id:
        return redirect("custom_auth:delete_account")

    deletion = AccountDeletion.objects.filter(user=target.user).first()
    # 本人が申請した退会は、本人だけが取り消せる
    can_cancel = bool(deletion and deletion.group_id == group.id)

    if request.method == "POST" and "cancel" in request.POST:
        try:
            if account_deletion.cancel(target.user_id, group=group, actor=request.user):
                messages.success(request, "%s さんの削除を取り消しました。" % target.user.get_display_name())
        except account_deletion.AccountDeletionError as err:
            messages.error(request, str(err))
        return redirect("custom_auth_group:members", group_id=group.id)

    form = AccountDeletionForm(request.POST or None, actor=request.user, target=target.user)
    error = ""
    if request.method == "POST" and form.is_valid():
        try:
            if form.cleaned_data["timing"] == form.NOW:
                name = account_deletion.delete_now(target.user_id, group=group, actor=request.user)
                messages.success(request, "%s さんのアカウントを完全に削除しました。" % name)
            else:
                deletion = account_deletion.schedule(target.user_id, group=group, actor=request.user)
                messages.success(
                    request,
                    "%s さんのアカウントを %s に削除します。"
                    % (target.user.get_display_name(), deletion.scheduled_for),
                )
            return redirect("custom_auth_group:members", group_id=group.id)
        except account_deletion.AccountDeletionError as err:
            error = str(err)

    reason = account_deletion.blocking_reason(target.user, group)
    context = {
        "group": group,
        "target": target,
        "form": form,
        "deletion": deletion,
        "can_cancel": can_cancel,
        "error": error or reason,
        "blocked": bool(reason),
        "grace_days": account_deletion.GRACE_DAYS,
    }
    return render(request, "group/delete_member.html", context)
