import os.path
from enum import Enum
from io import BytesIO
from secrets import token_hex

import requests
from behaviors.behaviors import Published, Timestamped
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.validators import URLValidator
from django.db import models
from django.template import engines
from django.utils.html import escapejs
from PIL import Image as PILImage

from djnd_supporters.mautic_api import MauticApi

# Create your models here.

mautic_api = MauticApi()


class DonationType(Enum):
    PARLAMETER_SI = "PARLAMETER_SI"
    PARLAMETER_HR = "PARLAMETER_HR"
    PARLAMETER_BA = "PARLAMETER_BA"
    DJND = "DJND"

    @classmethod
    def choices(cls):
        return tuple((i.name, i.value) for i in cls)


class OptionalSchemeURLValidator(URLValidator):
    def __call__(self, value):
        if "://" not in value:
            # Validate as if it were http://
            value = "http://" + value
        super(OptionalSchemeURLValidator, self).__call__(value)


class Subscriber(User, Timestamped):
    token = models.TextField(blank=False, null=False, default="")
    name = models.CharField(default="Anonimnež_ica", max_length=128)
    mautic_id = models.IntegerField(null=True, blank=True, unique=True)
    address = models.TextField(null=True, blank=True)
    customer_id = models.TextField(
        null=True, blank=True, help_text="Braintree customer id"
    )

    def save(self, *args, **kwargs):
        if not self.pk and not self.token:
            self.token = token_hex(16)
            self.username = self.token
        elif not self.pk and not self.username:
            self.username = self.token
        super(Subscriber, self).save(*args, **kwargs)

    def save_to_mautic(self, email):
        response, response_status = mautic_api.createContact(
            email=email, name=self.name if self.name else "", token=self.token
        )
        if response_status == 200:
            self.mautic_id = response["contact"]["id"]
            self.save()
            return self, 200
        else:
            return response, response_status

    def update_contact(self, data):
        response, response_status = mautic_api.patchContact(
            id=self.mautic_id, data=data
        )
        return response, response_status

    def __str__(self):
        return "Subscriber_" + str(self.name)


class Transaction(Timestamped):
    subscriber = models.ForeignKey(
        "Subscriber",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transactions",
    )
    nonce = models.TextField(null=True, blank=True)
    amount = models.DecimalField(default=0.0, decimal_places=1, max_digits=20)
    is_paid = models.BooleanField(default=True)
    payment_method = models.CharField(max_length=50, default="braintree")
    reference = models.CharField(max_length=50, null=True, blank=True)
    transaction_timestamp = models.DateTimeField(null=True, blank=True)
    disbursement_timestamp = models.DateTimeField(null=True, blank=True)
    campaign = models.ForeignKey(
        "DonationCampaign",
        related_name="donations",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    account = models.ForeignKey(
        "Account",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="transactions",
    )
    transaction_id = models.CharField(max_length=128, null=True, blank=True)
    subscription = models.ForeignKey(
        "Subscription",
        related_name="transactions",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    referrer = models.TextField(null=True, blank=True)

    def __str__(self):
        return (
            (self.subscriber.name if self.subscriber else "?")
            + " -> "
            + str(self.amount)
        )

    def get_amount(self):
        try:
            amount = self.__getattribute__("recurringdonation").amount * 12
        except:
            amount = self.amount
        return amount


class Subscription(Timestamped):
    subscriber = models.ForeignKey(
        "Subscriber",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subscriptions",
    )
    token = models.TextField(null=True, blank=True)
    amount = models.DecimalField(default=0.0, decimal_places=1, max_digits=20)
    subscription_id = models.CharField(max_length=128, null=True, blank=True)
    type = models.CharField(max_length=50, default="braintree")
    campaign = models.ForeignKey(
        "DonationCampaign",
        related_name="subscriptions",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    account = models.ForeignKey(
        "Account",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="subscriptions",
    )
    is_active = models.BooleanField(default=False)
    referrer = models.TextField(null=True, blank=True)

    def __str__(self):
        return (
            (self.subscriber.name if self.subscriber else "?")
            + " -> "
            + str(self.amount)
        )


class Image(Timestamped):
    donation = models.OneToOneField("Transaction", on_delete=models.CASCADE)
    token = models.TextField(blank=False, null=False, default="1234567890")
    image = models.ImageField(upload_to="images")
    url = models.CharField(
        max_length=200, null=True, blank=True, validators=[OptionalSchemeURLValidator()]
    )
    thumbnail = models.ImageField(upload_to="thumbs")

    def save(self, *args, **kwargs):
        if not self.pk:
            self.token = token_hex(16)

        if self.image:
            if not self.make_thumbnail():
                # set to a default thumbnail
                raise Exception("Could not create thumbnail - is the file type valid?")
        if self.url:
            if "://" not in self.url:
                self.url = "https://" + self.url

        super(Image, self).save(*args, **kwargs)

    def get_upload_url(self):
        return settings.UPLOAD_IMAGE_URL + self.token

    def make_thumbnail(self):

        image = PILImage.open(self.image)
        image.thumbnail(settings.THUMB_SIZE, PILImage.ANTIALIAS)

        thumb_name, thumb_extension = os.path.splitext(self.image.name)
        thumb_extension = thumb_extension.lower()

        thumb_filename = thumb_name + "_thumb" + thumb_extension

        if thumb_extension in [".jpg", ".jpeg"]:
            FTYPE = "JPEG"
        elif thumb_extension == ".gif":
            FTYPE = "GIF"
        elif thumb_extension == ".png":
            FTYPE = "PNG"
        else:
            return False  # Unrecognized file type

        # Save thumbnail to in-memory file as StringIO
        temp_thumb = BytesIO()
        image.save(temp_thumb, FTYPE)
        temp_thumb.seek(0)

        # set save=False, otherwise it will run in an infinite loop
        self.thumbnail.save(thumb_filename, ContentFile(temp_thumb.read()), save=False)
        temp_thumb.close()

        return True


class DonationNotificationHook(Timestamped):
    campaigns = models.ManyToManyField(
        "DonationCampaign",
        blank=True,
        related_name="notification_hooks",
    )

    class Method(models.TextChoices):
        GET = "GET", "GET"
        # OPTIONS = "OPTIONS", "OPTIONS"
        # HEAD = "HEAD", "HEAD"
        POST = "POST", "POST"
        PUT = "PUT", "PUT"
        PATCH = "PATCH", "PATCH"
        # DELETE = "DELETE", "DELETE"

    class ContentType(models.TextChoices):
        JSON = "application/json", "JSON"
        FORM = "application/x-www-form-urlencoded", "Form"

    url = models.CharField(
        max_length=256,
        null=True,
        blank=True,
        validators=[OptionalSchemeURLValidator()],
    )
    method = models.CharField(
        max_length=16,
        choices=Method.choices,
        default=Method.GET,
    )
    content_type = models.CharField(
        max_length=128,
        null=True,
        blank=True,
        choices=ContentType.choices,
    )
    data_template = models.TextField(
        null=True,
        blank=True,
        help_text="Template za podatke, ki se pošljejo na URL. Lahko uporabiš Django template sintakso.",
    )

    def __str__(self):
        return f"Notification Hook {self.id} | {self.url}"

    def send_notification_hook(self, context):
        if not self.url:
            return

        content_type = self.content_type
        if self.method in ["POST", "PUT", "PATCH"] and not content_type:
            content_type = "application/x-www-form-urlencoded"
        if self.method in ["GET"] and content_type:
            content_type = None

        headers = {}
        if content_type:
            headers["Content-Type"] = content_type

        if "transaction" not in context:
            return
        transaction = context["transaction"]
        ctx_id = f"novdan.si;{transaction.campaign.slug};{transaction.id}"
        ctx_kind = f"donation{';monthly' if transaction.subscription else ''}{';flik' if 'flik' in transaction.payment_method else ''}"
        ctx_name = (
            transaction.subscriber.name
            if transaction.subscriber and transaction.subscriber.name
            else ""
        )
        ctx_amount = format(transaction.amount, ".2f")
        ctx_message = ""
        ctx = {
            "id": ctx_id,
            "kind": ctx_kind,
            "name": escapejs(ctx_name),
            "amount": ctx_amount,
            "message": escapejs(ctx_message),
        }

        template = engines["django"].from_string(self.data_template)
        data = template.render({**context, "ctx": ctx})

        try:
            response = requests.request(
                method=self.method,
                url=self.url,
                headers=headers,
                data=data,
                timeout=10,
            )
            response.raise_for_status()
        except Exception as e:
            # TODO send sentry error
            print(e)


class DonationCampaign(Timestamped):
    name = models.CharField(max_length=128, verbose_name="Ime donacijske kampanje")
    slug = models.CharField(
        max_length=32,
        verbose_name="Slug",
        help_text="Male črke, brez presledkov (primer: danes-je-nov-dan). Je sestavni del URL-ja na frontendu za novičnike in donacije (npr. moj.djnd.si/danes-je-nov-dan/doniraj)",
    )
    title = models.CharField(
        null=True,
        blank=True,
        max_length=256,
        verbose_name="Naslov",
        help_text="Prikaže se na https://moj.djnd.si/&lt;slug&gt;/doniraj",
    )
    subtitle = models.TextField(
        null=True,
        blank=True,
        verbose_name="Podnaslov",
        help_text="Prikaže se na https://moj.djnd.si/&lt;slug&gt;/doniraj",
    )
    upn_name = models.CharField(
        null=True,
        blank=True,
        max_length=32,
        verbose_name="UPN namen na plačilnem nalogu",
        default="Donacija",
    )
    has_upn = models.BooleanField(default=True, verbose_name="Sprejemamo UPN donacije?")
    iban = models.ForeignKey(
        "Iban",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="campaigns",
    )
    has_flik = models.BooleanField(
        default=False, verbose_name="Sprejemamo flik donacije?"
    )
    has_flik_subscription = models.BooleanField(
        default=False, verbose_name="Sprejemamo flik mesečne donacije?"
    )
    flik_api = models.ForeignKey(
        "FlikApi",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="campaigns",
    )
    has_braintree = models.BooleanField(
        default=True, verbose_name="Sprejemamo braintree enkratne donacije?"
    )
    has_braintree_subscription = models.BooleanField(
        default=True, verbose_name="Sprejemamo braintree mesečne donacije?"
    )
    braintree_api = models.ForeignKey(
        "BraintreeApi",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="campaigns",
    )
    upn_email_template = models.IntegerField(
        null=True, blank=True, verbose_name="Mautic email ID za UPN donacijo"
    )
    onetime_donation_email_template = models.IntegerField(
        null=True, blank=True, verbose_name="Mautic email ID za enkratno donacijo"
    )
    bt_subscription_email_template = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="Mautic email ID za braintree mesečno donacijo (prvi email)",
    )
    has_upload_image = models.BooleanField(
        default=False, help_text="Has donation uploading image"
    )
    web_hook_url = models.TextField(
        help_text="Web hook for subscription events", null=True, blank=True
    )
    braintee_subscription_plan_id = models.CharField(
        max_length=32,
        verbose_name="Braintree subscription plan id",
        null=True,
        blank=True,
    )
    charged_unsuccessfully_email = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="Mautic email ID za neuspešno obračunano braintree mesečno donacijo",
    )
    subscription_canceled_email = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="Mautic email ID za preklic braintree mesečnih donacij",
    )
    subscription_charged_successfully = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="Mautic email ID za uspešno obračunano braintree mesečno donacijo",
    )
    flik_subscription_request_email_template = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="Mautic email ID za flik mesečno donacijo",
    )
    flik_subscription_cancelled_email_template = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="Mautic email ID za preklic flik mesečne donacije",
    )
    flik_subscription_timeout_email_template = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="Mautic email ID za potek flik mesečne donacije",
    )
    segment = models.IntegerField(
        null=True, blank=True, verbose_name="Mautic segment ID"
    )
    welcome_email_tempalte = models.IntegerField(
        null=True, blank=True, verbose_name="Mautic email ID za welcome mail"
    )
    edit_subscriptions_email_template = models.IntegerField(
        null=True, blank=True, verbose_name="Mautic email ID za urejanje naročnine"
    )
    redirect_url = models.URLField(
        null=True, blank=True, help_text="Redirect url on success"
    )
    css_file = models.FileField(upload_to="css", null=True, blank=True)
    braintree_merchant_account_id = models.CharField(
        null=True,
        blank=True,
        max_length=128,
        help_text="ID of braintree merchant account.",
    )
    add_to_newsletter_confirmation_required = models.BooleanField(
        default=False, verbose_name="Prijava na novičnik zahteva potrditev"
    )
    terms_of_use = models.FileField(
        upload_to="terms_of_use",
        null=True,
        blank=True,
        help_text="Pogoji doniranja - datoteka se prikaže kot povezava na strani z donacijami",
    )
    terms_of_use_text = models.TextField(
        null=True,
        blank=True,
        verbose_name="Pogoji doniranja - besedilo, ki se prikaže namesto povezave, npr. 'Pogoji doniranja'",
        help_text=(
            "Če se začne z 'html:' potem se bo interpretiralo kot html, "
            "npr. za dodajanje linkov, odebelitev, ipd. V htmlju se link definiran spodaj ne "
            "upošteva - dodaj linke direktno v html."
        ),
    )

    def __str__(self):
        return self.name


class Account(Timestamped):
    name = models.CharField(max_length=128, verbose_name="Ime računa")

    def __str__(self):
        return self.name


class FlikApi(Timestamped):
    name = models.CharField(max_length=128, verbose_name="Ime/lastnik Flik API ključa")
    account = models.ForeignKey(
        "Account",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="flik_apis",
    )
    api_key = models.CharField(max_length=128, verbose_name="Flik API ključ")
    shared_secret = models.CharField(
        max_length=128,
        verbose_name="Flik SS",
        help_text="Secure secret za flik donacije",
    )
    obb_api_key = models.CharField(
        max_length=128, verbose_name="Flik OBB API ključ", null=True, blank=True
    )
    obb_shared_secret = models.CharField(
        max_length=128,
        verbose_name="Flik OBB SS",
        help_text="Secure secret za flik OBB donacije",
        null=True,
        blank=True,
    )
    username = models.CharField(max_length=128, verbose_name="Flik username")
    password = models.CharField(max_length=128, verbose_name="Flik password")

    def __str__(self):
        return self.name


class Iban(Timestamped):
    company_name = models.CharField(max_length=128, verbose_name="Ime podjetja")
    account = models.ForeignKey(
        "Account",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ibans",
    )
    iban = models.CharField(max_length=34, verbose_name="IBAN")
    address_1 = models.TextField(verbose_name="Ulica")
    address_2 = models.TextField(verbose_name="Pošta")

    def __str__(self):
        return self.company_name


class BraintreeApi(Timestamped):
    class Environment(models.TextChoices):
        PRODUCTION = "production", "production"
        SANDBOX = "sandbox", "sandbox"

    name = models.CharField(
        max_length=128, verbose_name="Ime/lastnik Braintree API ključa"
    )
    account = models.ForeignKey(
        "Account",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="braintree_apis",
    )
    env = models.CharField(
        max_length=32,
        choices=Environment,
        default=Environment.PRODUCTION,
        verbose_name="Braintree environment",
    )
    merchant_id = models.CharField(max_length=128, verbose_name="Braintree merchant id")
    public_key = models.CharField(max_length=128, verbose_name="Braintree public key")
    private_key = models.CharField(max_length=128, verbose_name="Braintree private key")

    def __str__(self):
        return self.name


class BraintreeCustomer(Timestamped):
    subscriber = models.ForeignKey(
        "Subscriber",
        on_delete=models.CASCADE,
        related_name="braintree_customers",
    )
    braintree_api = models.ForeignKey(
        "BraintreeApi",
        on_delete=models.CASCADE,
    )
    customer_id = models.CharField(max_length=128, verbose_name="Braintree customer id")

    def __str__(self):
        return f"{self.subscriber.name} - {self.customer_id}"


class PredefinedAmount(Timestamped):
    donation_campaign = models.ForeignKey(
        "DonationCampaign", related_name="amounts", on_delete=models.CASCADE
    )
    amount = models.IntegerField()
    one_time_amount = models.BooleanField(
        default=True, help_text="Enable amount for one time donation"
    )
    recurring_amount = models.BooleanField(
        default=True, help_text="Enable amount for recurring donation"
    )


class CampaignQuestion(Timestamped):
    class QuestionType(models.TextChoices):
        SEGMENT_CHECKBOX = "segment_checkbox", "segment_checkbox"

    donation_campaign = models.ForeignKey(
        "DonationCampaign", related_name="questions", on_delete=models.CASCADE
    )
    question = models.TextField(
        verbose_name="Vprašanje",
        help_text=(
            "Besedilo vprašanja. Če se začne z 'html:' potem se bo interpretiralo kot html, "
            "npr. za dodajanje linkov, odebelitev, ipd. V htmlju se link definiran spodaj ne "
            "upošteva - dodaj linke direktno v html."
        ),
    )
    link = models.URLField(
        max_length=256,
        null=True,
        blank=True,
        help_text="Optional link for question, e.g. to explain why you are asking this question. Terms of use, privacy policy, etc.",
    )
    url_text = models.CharField(
        max_length=256,
        null=True,
        blank=True,
        verbose_name="Besedilo povezave",
        help_text="Besedilo, ki se prikaže namesto URL-ja, npr. 'Terms of use'",
    )
    segment_id = models.IntegerField(
        null=True,
        blank=True,
        help_text="Mautic segment ID that will be applied to subscriber if they check the box for this question",
    )
    welcome_email_tempalte = models.IntegerField(
        null=True, blank=True, verbose_name="Mautic email ID za welcome mail"
    )
    add_to_newsletter_confirmation_required = models.BooleanField(
        default=False, verbose_name="Prijava na novičnik zahteva potrditev"
    )
    required = models.BooleanField(default=False)
    order = models.IntegerField(default=0)
    field_type = models.CharField(
        max_length=32,
        choices=QuestionType.choices,
        default=QuestionType.SEGMENT_CHECKBOX,
    )


def _generate_uid():
    return token_hex(16)


class OneTimeUID(Timestamped):
    uid = models.CharField(max_length=32, unique=True, default=_generate_uid)
    customer_id = models.CharField(max_length=128, null=True, blank=True)
    used = models.BooleanField(default=False)
