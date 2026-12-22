from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from shift.models import (
    AttendanceApproval,
    AttendanceClosing,
    AttendanceRecord,
    AttendanceSetting,
    DateOpeningSchedule,
    FeatureSetting,
    OpeningScheduleType,
    ShiftAssignment,
    ShiftDeadline,
    ShiftEntry,
    ShiftSwapRequest,
    SlackNotificationSetting,
    StaffingRequirement,
    TimeSlot,
    WorkType,
)


@admin.register(TimeSlot)
class TimeSlotAdmin(SimpleHistoryAdmin):
    fieldsets = ((None, {"fields": ("group", "name", "start_time", "end_time", "is_active")}),)
    list_display = ("id", "group", "name", "start_time", "end_time", "is_active", "updated_at")
    list_filter = ("group", "is_active")
    search_fields = ("name", "group__name")
    ordering = ("group", "start_time")


@admin.register(OpeningScheduleType)
class OpeningScheduleTypeAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "name", "color", "blocks_shift_input", "is_active", "display_order")}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = ("id", "group", "name", "color", "blocks_shift_input", "is_active", "display_order", "updated_at")
    list_filter = ("group", "blocks_shift_input", "is_active")
    search_fields = ("name", "group__name")
    readonly_fields = ("created_at", "updated_at")


@admin.register(ShiftDeadline)
class ShiftDeadlineAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "period_start", "period_end", "deadline_date")}),
        ("info", {"fields": ("note", "reminder_sent_at", "personal_reminder_sent_at")}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = ("id", "group", "period_start", "period_end", "deadline_date", "reminder_sent_at", "updated_at")
    list_filter = ("group",)
    search_fields = ("group__name", "note")
    readonly_fields = ("created_at", "updated_at")

    def save_model(self, request, obj, form, change):
        dates_changed = change and {"period_start", "period_end", "deadline_date"} & set(form.changed_data)
        if dates_changed:
            # 設定画面と同じく、日付を動かしたらリマインドを送り直せるようにする
            obj.reminder_sent_at = None
            obj.personal_reminder_sent_at = None
            obj.personal_reminder_claimed_at = None
            obj.reminder_deliveries.all().delete()
        super().save_model(request, obj, form, change)


@admin.register(DateOpeningSchedule)
class DateOpeningScheduleAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "work_date", "schedule_type")}),
        ("info", {"fields": ("note",)}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = ("id", "group", "work_date", "schedule_type", "updated_at")
    list_filter = ("group", "schedule_type", "work_date")
    search_fields = ("group__name", "note")
    readonly_fields = ("created_at", "updated_at")


@admin.register(StaffingRequirement)
class StaffingRequirementAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "time_slot", "weekday", "required_count")}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = ("id", "group", "time_slot", "weekday", "required_count", "updated_at")
    list_filter = ("group", "weekday")
    search_fields = ("group__name", "time_slot__name")
    readonly_fields = ("created_at", "updated_at")


@admin.register(ShiftAssignment)
class ShiftAssignmentAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "user", "work_date", "time_slot")}),
        ("info", {"fields": ("note", "is_published", "published_at")}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = ("id", "group", "user", "work_date", "time_slot", "is_published", "updated_at")
    list_filter = ("group", "is_published", "work_date")
    search_fields = ("user__username", "group__name", "note")
    readonly_fields = ("created_at", "updated_at")


@admin.register(ShiftEntry)
class ShiftEntryAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "user", "work_date", "time_slot")}),
        ("info", {"fields": ("status", "note")}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = ("id", "group", "user", "work_date", "time_slot", "status", "updated_at")
    list_filter = ("group", "status", "work_date", "time_slot")
    search_fields = ("user__username", "group__name", "note")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AttendanceSetting)
class AttendanceSettingAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "is_enabled", "allow_manual_input", "allow_clock_button")}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = ("id", "group", "is_enabled", "allow_manual_input", "allow_clock_button", "updated_at")
    list_filter = ("is_enabled", "allow_manual_input", "allow_clock_button")
    search_fields = ("group__name", "group__name_jp")
    readonly_fields = ("created_at", "updated_at")


@admin.register(WorkType)
class WorkTypeAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "name", "hourly_rate", "is_active", "display_order")}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = ("id", "group", "name", "hourly_rate", "is_active", "display_order", "updated_at")
    list_filter = ("group", "is_active")
    search_fields = ("name", "group__name")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AttendanceRecord)
class AttendanceRecordAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "user", "work_date")}),
        ("info", {"fields": ("work_type", "hourly_rate", "start_time", "end_time", "break_minutes", "source", "note")}),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = (
        "id",
        "group",
        "user",
        "work_date",
        "work_type",
        "start_time",
        "end_time",
        "break_minutes",
        "hourly_rate",
        "source",
        "updated_at",
    )
    list_filter = ("group", "source", "work_type", "work_date")
    search_fields = ("user__username", "group__name", "note")
    readonly_fields = ("created_at", "updated_at")


@admin.register(SlackNotificationSetting)
class SlackNotificationSettingAdmin(SimpleHistoryAdmin):
    fieldsets = (
        (None, {"fields": ("group", "is_enabled", "webhook_url", "mention")}),
        (
            "notify",
            {
                "fields": (
                    "notify_deadline_reminder",
                    "reminder_days_before",
                    "notify_shift_confirmed",
                    "notify_schedule_changed",
                )
            },
        ),
        ("audit", {"fields": ("created_at", "updated_at")}),
    )
    list_display = (
        "id",
        "group",
        "is_enabled",
        "notify_deadline_reminder",
        "reminder_days_before",
        "notify_shift_confirmed",
        "notify_schedule_changed",
        "updated_at",
    )
    list_filter = ("is_enabled", "notify_deadline_reminder", "notify_shift_confirmed", "notify_schedule_changed")
    search_fields = ("group__name", "group__name_jp")
    readonly_fields = ("created_at", "updated_at")


@admin.register(FeatureSetting)
class FeatureSettingAdmin(SimpleHistoryAdmin):
    list_display = (
        "group",
        "assignment_enabled",
        "compare_enabled",
        "overtime_enabled",
        "swap_enabled",
        "ical_enabled",
        "updated_at",
    )
    search_fields = ("group__name", "group__name_jp")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AttendanceApproval)
class AttendanceApprovalAdmin(SimpleHistoryAdmin):
    list_display = ("group", "user", "month", "status", "submitted_at", "reviewed_at", "reviewed_by")
    list_filter = ("group", "status", "month")
    search_fields = ("user__username", "group__name")


@admin.register(AttendanceClosing)
class AttendanceClosingAdmin(SimpleHistoryAdmin):
    list_display = ("group", "month", "closed_at", "closed_by")
    list_filter = ("group", "month")


@admin.register(ShiftSwapRequest)
class ShiftSwapRequestAdmin(SimpleHistoryAdmin):
    """状態だけを書き換えると確定シフトとずれるので、閲覧と削除だけができる"""

    list_display = ("group", "assignment", "requester", "accepted_by", "status", "updated_at")
    list_filter = ("group", "status")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
