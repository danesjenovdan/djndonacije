from django.contrib import admin
from django.contrib.admin import AdminSite
from django.urls import reverse
from django.utils.html import format_html
from django_admin_inline_paginator_plus.admin import TabularInlinePaginated
from import_export import resources
from import_export.admin import ImportExportModelAdmin

from djnd_supporters.models import (
    Account,
    BraintreeApi,
    CampaignQuestion,
    DonationCampaign,
    DonationNotificationHook,
    FlikApi,
    Iban,
    PredefinedAmount,
    Subscriber,
    Subscription,
    Transaction,
)


class TransactionResource(resources.ModelResource):

    class Meta:
        model = Transaction


class SubscriptionResource(resources.ModelResource):

    class Meta:
        model = Subscription


class SubscriberResource(resources.ModelResource):

    class Meta:
        model = Subscriber


class TransactionInline(admin.TabularInline):
    readonly_fields = ["created"]
    # fields = ['created', 'email_content']
    model = Transaction
    extra = 0
    autocomplete_fields = ["campaign", "account", "subscription"]


class TransactionPaginatedInline(TabularInlinePaginated):
    readonly_fields = ["created", "subscriber"]
    model = Transaction
    autocomplete_fields = ["campaign", "account", "subscription"]
    ordering = ("-created",)
    per_page = 5


class SubscriptionInline(admin.TabularInline):
    readonly_fields = ["created"]
    # fields = ['created', 'email_content']
    # search_fields = ['subscriber__token']
    model = Subscription
    extra = 0
    autocomplete_fields = ["campaign", "account"]


class SubscriberAdmin(ImportExportModelAdmin):
    readonly_fields = ["token", "mautic_id"]
    resource_class = SubscriberResource
    search_fields = ["token", "mautic_id"]

    inlines = (TransactionInline, SubscriptionInline)


class AmountInlineAdmin(admin.TabularInline):
    readonly_fields = ["created", "modified"]
    model = PredefinedAmount
    extra = 0


class CampaignQuestionInlineAdmin(admin.StackedInline):
    model = CampaignQuestion
    exclude = ("question", "url_text")
    extra = 0


class DonationNotificationHookInlineAdmin(admin.TabularInline):
    model = DonationNotificationHook.campaigns.through
    extra = 0


class DonationCampaignAdmin(admin.ModelAdmin):
    inlines = [
        CampaignQuestionInlineAdmin,
        AmountInlineAdmin,
        DonationNotificationHookInlineAdmin,
    ]
    readonly_fields = [
        "mautic_manage_subscription_url",
        "mautic_confirm_subscription_url",
    ]
    search_fields = ["name", "slug"]
    fieldsets = [
        (
            None,
            {
                "fields": ["name"],
            },
        ),
        (
            "Novičnik",
            {
                "fields": [
                    # "segment",
                    # "welcome_email_tempalte",
                    # "add_to_newsletter_confirmation_required",
                    "mautic_confirm_subscription_url",
                    # "edit_subscriptions_email_template",
                    "mautic_manage_subscription_url",
                ],
            },
        ),
        (
            "Donacije",
            {
                "fields": [
                    "has_upn",
                    "iban",
                    "upn_name",
                    "upn_email_template",
                    "has_flik",
                    "has_flik_subscription",
                    "flik_api",
                    "has_braintree",
                    "braintree_api",
                    "has_braintree_subscription",
                    "onetime_donation_email_template",
                    "bt_subscription_email_template",
                    "subscription_charged_successfully",
                    "charged_unsuccessfully_email",
                    "subscription_canceled_email",
                    "flik_subscription_request_email_template",
                    "flik_subscription_cancelled_email_template",
                    "flik_subscription_timeout_email_template",
                    "braintee_subscription_plan_id",
                    "web_hook_url",
                    "braintree_merchant_account_id",
                ],
            },
        ),
        (
            "Nastavitve za frontend [https://moj.djnd.si/]",
            {
                "fields": [
                    "slug",
                    "title_sl",
                    "title_en",
                    "subtitle_sl",
                    "subtitle_en",
                    "css_file",
                    "terms_of_use_text_sl",
                    "terms_of_use_text_en",
                    "terms_of_use",
                ],
            },
        ),
    ]

    def mautic_manage_subscription_url(self, obj):
        return f"https://moj.djnd.si/{obj.slug}/urejanje-narocnine?token={{contactfield=token}}&email={{contactfield=email}}"

    def mautic_confirm_subscription_url(self, obj):
        if obj.add_to_newsletter_confirmation_required:
            return f"https://moj.djnd.si/{obj.slug}/prijava-uspesna?segment_id={obj.segment}&token={{contactfield=token}}&email={{contactfield=email}}"
        else:
            return "/"


class TransactionAdmin(ImportExportModelAdmin):
    change_list_template = "admin/djnd_supporters/transaction/change_list.html"
    readonly_fields = (
        "subscriber",
        "transaction_id",
        "amount",
        "address",
        "created",
    )
    list_display = (
        "amount",
        "subscriberName",
        "address",
        "is_paid",
        "transaction_timestamp",
        "disbursement_timestamp",
        "payment_method",
        "campaign",
        "account",
    )
    list_filter = ("account", "campaign", "amount", "is_paid", "payment_method")
    resource_class = TransactionResource
    search_fields = ["subscriber__token", "transaction_id"]
    autocomplete_fields = ["account", "subscription", "campaign"]
    list_select_related = ["account", "campaign", "subscriber"]

    def subscriberName(self, obj):
        if obj.subscriber:
            return obj.subscriber.name
        else:
            return ""

    def address(self, obj):
        if obj.subscriber:
            return obj.subscriber.address
        else:
            return ""


class SubscriptionAdmin(ImportExportModelAdmin):
    readonly_fields = ("subscriber", "campaign", "subscription_id", "amount", "address")
    list_display = (
        "amount",
        "subscriberName",
        "address",
        "created",
        "campaign",
        "subscription_id",
        "type",
        "is_active",
        "account",
    )
    list_filter = ("account", "amount", "campaign")
    resource_class = SubscriptionResource
    search_fields = ["subscriber__token", "subscription_id"]
    list_select_related = ["campaign", "subscriber"]
    inlines = [TransactionPaginatedInline]

    def subscriberName(self, obj):
        if obj.subscriber:
            return obj.subscriber.name
        else:
            return ""

    def address(self, obj):
        if obj.subscriber:
            return obj.subscriber.address
        else:
            return ""


class AccountAdmin(admin.ModelAdmin):
    list_display = ("name", "monthly_report_link")
    search_fields = ["name"]

    def monthly_report_link(self, obj):
        url = reverse("supporters:transaction-export-monthly-form", args=[obj.id])
        return format_html('<a href="{}">Export Monthly Report</a>', url)


class FlikApiAdmin(admin.ModelAdmin):
    list_display = ("name", "account")
    search_fields = ["name", "account__name"]
    autocomplete_fields = ["account"]


class IbanAdmin(admin.ModelAdmin):
    list_display = ("iban", "account")
    search_fields = ["iban", "account__name"]
    autocomplete_fields = ["account"]


class BraintreeApiAdmin(admin.ModelAdmin):
    list_display = ("name", "account", "export_link")
    search_fields = ["name", "account__name"]
    autocomplete_fields = ["account"]

    def export_link(self, obj):
        url = reverse("supporters:transaction-export", args=[obj.id])
        return format_html('<a href="{}">Export CSV</a>', url)

    export_link.short_description = "Export"


class DonationNotificationHookAdmin(admin.ModelAdmin):
    readonly_fields = ("created", "modified")
    fields = (
        "created",
        "modified",
        # "campaigns",
        "url",
        "method",
        "content_type",
        "data_template",
    )
    search_fields = ["url"]


admin.site.register(Iban, IbanAdmin)
admin.site.register(FlikApi, FlikApiAdmin)
admin.site.register(BraintreeApi, BraintreeApiAdmin)
admin.site.register(Transaction, TransactionAdmin)
admin.site.register(Subscription, SubscriptionAdmin)
admin.site.register(DonationCampaign, DonationCampaignAdmin)
admin.site.register(Subscriber, SubscriberAdmin)
admin.site.register(Account, AccountAdmin)
admin.site.register(DonationNotificationHook, DonationNotificationHookAdmin)


_SETTINGS_MODELS = {"Account", "FlikApi", "Iban", "BraintreeApi"}
_SETTINGS_ORDER = ["Account", "FlikApi", "Iban", "BraintreeApi"]


class CustomAdminSite(AdminSite):
    def get_app_list(self, request, app_label=None):
        app_list = super().get_app_list(request, app_label)

        settings_models = []
        for app in app_list:
            remaining = [
                m for m in app["models"] if m["object_name"] not in _SETTINGS_MODELS
            ]
            moved = [m for m in app["models"] if m["object_name"] in _SETTINGS_MODELS]
            app["models"] = remaining
            settings_models.extend(moved)

        app_list = [app for app in app_list if app["models"]]

        if settings_models:
            settings_models.sort(
                key=lambda m: (
                    _SETTINGS_ORDER.index(m["object_name"])
                    if m["object_name"] in _SETTINGS_ORDER
                    else len(_SETTINGS_ORDER)
                )
            )
            app_list.append(
                {
                    "name": "Settings",
                    "app_label": "settings",
                    "app_url": "#",
                    "has_module_perms": True,
                    "models": settings_models,
                }
            )

        return app_list


admin.site.__class__ = CustomAdminSite
