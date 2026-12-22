from django.urls import path

from . import assignment_views, attendance_views, closing_views, feature_views, ical_views, swap_views, views

app_name = "shift"
urlpatterns = [
    path("", views.index, name="index"),
    path("calendar/<int:group_id>/", views.shift_calendar, name="shift_calendar"),
    path("confirm/<int:group_id>/", views.shift_confirm, name="shift_confirm"),
    path("entry-table/<int:group_id>/", views.entry_table, name="entry_table"),
    path("schedule/", views.schedule_index, name="schedule_index"),
    path("schedule/<int:group_id>/", views.schedule, name="schedule"),
    path("schedule/<int:group_id>/view/", views.schedule_member, name="schedule_member"),
    path("schedule/<int:group_id>/settings/", views.schedule_settings, name="schedule_settings"),
    path("schedule/<int:group_id>/deadlines/<int:deadline_id>/delete/", views.deadline_delete, name="deadline_delete"),
    path(
        "schedule/<int:group_id>/time-slots/<int:time_slot_id>/delete/", views.time_slot_delete, name="time_slot_delete"
    ),
    path("schedule/<int:group_id>/slack/", views.slack_settings, name="slack_settings"),
    path("calendar/", ical_views.calendar_settings, name="calendar_settings"),
    path("calendar/<str:token>.ics", ical_views.calendar_feed, name="calendar_feed"),
    path("swap/<int:group_id>/", swap_views.swap_requests, name="swap_requests"),
    path("features/<int:group_id>/", feature_views.feature_settings, name="feature_settings"),
    path("summary/", views.summary_index, name="summary_index"),
    path("summary/<int:group_id>/", views.summary, name="summary"),
    path("assignment/", assignment_views.assignment_index, name="assignment_index"),
    path("assignment/<int:group_id>/", assignment_views.assignment, name="assignment"),
    path("assignment/<int:group_id>/view/", assignment_views.assignment_member, name="assignment_member"),
    path("assignment/<int:group_id>/compare/", assignment_views.assignment_compare, name="assignment_compare"),
    path("attendance/", attendance_views.attendance_index, name="attendance_index"),
    path("attendance/admin/", attendance_views.attendance_admin_index, name="attendance_admin_index"),
    path("attendance/<int:group_id>/", attendance_views.attendance, name="attendance"),
    path("attendance/<int:group_id>/clock/", attendance_views.attendance_clock, name="attendance_clock"),
    path("attendance/<int:group_id>/submit/", closing_views.attendance_submit, name="attendance_submit"),
    path("attendance/<int:group_id>/closing/", closing_views.attendance_closing, name="attendance_closing"),
    path("attendance/<int:group_id>/settings/", attendance_views.attendance_settings, name="attendance_settings"),
    path("attendance/<int:group_id>/summary/", attendance_views.attendance_summary, name="attendance_summary"),
    path(
        "attendance/<int:group_id>/summary/csv/", attendance_views.attendance_summary_csv, name="attendance_summary_csv"
    ),
    path(
        "attendance/<int:group_id>/work-types/<int:work_type_id>/delete/",
        attendance_views.work_type_delete,
        name="work_type_delete",
    ),
]
