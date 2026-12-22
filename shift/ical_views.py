"""カレンダー連携（iCal）の設定と配信"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_safe

from custom_auth.models import Group
from shift import ical
from shift.models import CalendarFeed
from shift.slack import _absolute_url


@login_required
def calendar_settings(request):
    """自分のカレンダー連携の URL の発行・停止"""
    group_ids = ical.available_group_ids(request.user)
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "stop":
            # 機能が無効になったあとでも、本人が URL を消せるようにする
            CalendarFeed.objects.filter(user=request.user).delete()
            messages.success(request, "カレンダー連携を停止しました。")
        elif action == "issue" and group_ids:
            ical.issue(request.user)
            messages.success(request, "カレンダー連携の URL を発行しました。")
        else:
            messages.error(request, "操作が不正です。")
        return redirect("shift:calendar_settings")

    feed = CalendarFeed.objects.filter(user=request.user).first()
    url = _absolute_url(reverse("shift:calendar_feed", args=[feed.token])) if feed else ""
    context = {
        "feed": feed,
        "feed_url": url,
        "webcal_url": "webcal://%s" % url.split("://", 1)[1] if feed else "",
        "groups": Group.objects.filter(id__in=group_ids).order_by("name"),
    }
    response = render(request, "shift/calendar_settings.html", context)
    response["Cache-Control"] = "no-store"
    return response


@require_safe
def calendar_feed(request, token):
    """カレンダーアプリ向けの配信（ログイン不要。URL のトークンで本人を見分ける）"""
    feed = CalendarFeed.objects.select_related("user").filter(token=token, user__is_active=True).first()
    if feed is None:
        raise Http404
    response = HttpResponse(ical.build(feed.user), content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = 'inline; filename="shift.ics"'
    response["Cache-Control"] = "private, no-cache"
    response["X-Robots-Tag"] = "noindex"
    return response
