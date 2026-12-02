from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from .models import AssetSettings, DepreciationLine, DepreciationRun, FixedAsset


class ReadOnly(SimpleHistoryAdmin):
    """Amounts reach the books through `assets.services` only: the admin shows, it does not change or delete."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AssetSettings)
class AssetSettingsAdmin(SimpleHistoryAdmin):
    list_display = ("organization", "auto_depreciate", "last_number")
    readonly_fields = ("organization", "last_number")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(FixedAsset)
class FixedAssetAdmin(ReadOnly):
    list_display = ("label", "name", "organization", "account", "cost_center", "cost", "status")
    list_filter = ("status",)
    search_fields = ("name", "serial_number")


class DepreciationLineInline(admin.TabularInline):
    model = DepreciationLine
    extra = 0
    can_delete = False
    readonly_fields = ("asset", "amount")
    fields = ("asset", "amount")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(DepreciationRun)
class DepreciationRunAdmin(ReadOnly):
    list_display = ("label", "organization", "total", "status", "automatic")
    list_filter = ("status",)
    inlines = [DepreciationLineInline]
