"""オプション機能の設定"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from shift import features
from shift.forms import FeatureSettingForm
from shift.views import _get_group_for_user


@login_required
def feature_settings(request, group_id):
    """管理者がオプション機能をグループごとにオン・オフする"""
    group = _get_group_for_user(request, group_id, require_admin=True)
    form = FeatureSettingForm(request.POST or None, instance=features.get_setting(group))
    if request.method == "POST":
        if form.is_valid():
            form.save()
            messages.success(request, "オプション機能の設定を保存しました。")
            return redirect("shift:feature_settings", group_id=group.id)
        messages.error(request, "設定を保存できませんでした。")

    rows = [
        {
            "feature": feature,
            "field": form[feature.field_name],
            "requires": features.FEATURES.get(feature.requires),
        }
        for feature in features.FEATURES.values()
    ]
    return render(request, "shift/feature_settings.html", {"group": group, "form": form, "rows": rows})
