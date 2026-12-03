from django.contrib import admin
from simple_history.admin import SimpleHistoryAdmin

from .models import ClaimBatch, ClaimItem, ClaimReceipt, ClaimSequence, PreAuthorization


class ReadOnly(SimpleHistoryAdmin):
    """Claims reach the books through `claims.services` only: the admin shows, it does not change or delete."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PreAuthorization)
class PreAuthorizationAdmin(ReadOnly):
    list_display = ("number", "patient", "payer", "description", "requested_on", "status", "organization")
    list_filter = ("status",)
    search_fields = ("number", "description")


class ClaimItemInline(admin.TabularInline):
    model = ClaimItem
    extra = 0
    can_delete = False
    fields = ("invoice", "is_active", "claimed", "preauth_no", "answered", "approved", "rejected", "resolution")
    readonly_fields = fields


class ClaimReceiptInline(admin.TabularInline):
    model = ClaimReceipt
    extra = 0
    can_delete = False
    readonly_fields = ("voucher", "amount")


@admin.register(ClaimBatch)
class ClaimBatchAdmin(ReadOnly):
    list_display = ("label", "payer", "month", "status", "written_off", "organization")
    list_filter = ("status",)
    inlines = [ClaimItemInline, ClaimReceiptInline]


@admin.register(ClaimItem)
class ClaimItemAdmin(ReadOnly):
    list_display = ("batch", "invoice", "claimed", "approved", "rejected", "resolution", "is_active")
    list_filter = ("answered", "resolution", "is_active")


@admin.register(ClaimReceipt)
class ClaimReceiptAdmin(ReadOnly):
    list_display = ("batch", "voucher", "amount")


@admin.register(ClaimSequence)
class ClaimSequenceAdmin(ReadOnly):
    list_display = ("organization", "fiscal_year", "last_number")
