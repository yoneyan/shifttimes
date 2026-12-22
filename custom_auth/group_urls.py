from django.conf import settings
from django.urls import path

from . import billing_views, deletion_views, views

app_name = "custom_auth_group"
urlpatterns = [
    path("", views.list_groups, name="index"),
    path("<int:group_id>/", views.list_group, name="list"),
    path("add/", views.add_group, name="add"),
    path("<int:group_id>/members/", views.group_members, name="members"),
    path(
        "<int:group_id>/members/<int:membership_id>/remove/",
        views.remove_member,
        name="remove_member",
    ),
    path(
        "<int:group_id>/members/<int:membership_id>/delete/",
        deletion_views.delete_member,
        name="delete_member",
    ),
    path("<int:group_id>/leave/", views.leave_group, name="leave"),
    path("<int:group_id>/edit", views.edit_group, name="edit"),
    path("<int:group_id>/permission", views.group_permission, name="permission"),
    path("<int:group_id>/admin/", views.group_admin_home, name="admin_home"),
    path("<int:group_id>/register/", views.register_member, name="register_member"),
    path("<int:group_id>/register-admin/", views.register_admin, name="register_admin"),
]

# オンプレミスモードでは請求まわりの URL を一切生やさない。
# テンプレート側も billing_enabled で出し分けているので reverse されることはない
if settings.BILLING_ENABLED:
    urlpatterns += [
        path("<int:group_id>/billing/", billing_views.billing, name="billing"),
        path("<int:group_id>/billing/checkout/", billing_views.create_checkout_session, name="billing_checkout"),
        path("<int:group_id>/billing/success/", billing_views.billing_success, name="billing_success"),
        path("<int:group_id>/billing/change/", billing_views.change_plan, name="billing_change_plan"),
        path("<int:group_id>/billing/cancel/", billing_views.cancel_subscription, name="billing_cancel"),
        path("<int:group_id>/billing/resume/", billing_views.resume_subscription, name="billing_resume"),
        path("<int:group_id>/billing/portal/", billing_views.customer_portal, name="billing_portal"),
    ]
