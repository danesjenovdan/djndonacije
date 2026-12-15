from datetime import datetime, timedelta

import braintree
import requests
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.template.loader import get_template
from rest_framework import mixins, permissions, status, views, viewsets
from rest_framework.response import Response
from sentry_sdk import capture_exception, capture_message

from djnd_supporters import authentication, flik, models, serializers, utils
from djnd_supporters.captcha import validate_captcha
from djnd_supporters.flik_utils import create_flik_request, normalize_phone_number
from djnd_supporters.mautic_api import MauticApi
from djnd_supporters.views import getPDForDonation
from djndonacije import payment
from djndonacije.message_utils import send_zulip_msg
from djndonacije.qrcode import UPNQRException, generate_upnqr_svg

mautic_api = MauticApi()


class GetOrAddSubscriber(views.APIView):
    def get_subscriber_id(self, email):
        mautic_id = None
        response, response_status = mautic_api.getContactByEmail(email)
        if response_status == 200:
            contacts = response["contacts"]
            if contacts:
                mautic_id = list(contacts.keys())[0]
            else:
                subscriber = models.Subscriber.objects.create()
                subscriber.save()
                response, response_status = subscriber.save_to_mautic(email)
                if response_status != 200:
                    return Response({"msg": response}, status=response_status)
                else:
                    mautic_id = subscriber.mautic_id
        return mautic_id


class Subscribe(views.APIView):
    """
    Add subscriber od edit subscriptions
    POST:
        email
        segment / če pride zraven segment overide-i segment iz campaigna
        campaign
    """

    def send_donation_confirmation(self, mautic_id, campaign, transaction_id):
        """
        Send donation confirmation email if mautic_id, campaign and transaction_id are set
        """
        if transaction_id and campaign and mautic_id:
            donation = models.Transaction.objects.filter(
                id=transaction_id,
                is_paid=True,
                created__gte=datetime.now() - timedelta(minutes=5),
            ).first()
            if donation and campaign.onetime_donation_email_template:
                # send email if tempalte is setted in donation campaign
                response, response_status = mautic_api.sendEmail(
                    campaign.onetime_donation_email_template, mautic_id, {}
                )

    def post(self, request, format=None):
        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = data.get("email", None)
        segment = data.get("segment_id", None)
        campaign_slug = data.get("campaign_id", None)
        transaction_id = data.get("transaction_id", None)
        answers = data.get("answers", [])

        if campaign_slug:
            campaign = models.DonationCampaign.objects.filter(
                slug=campaign_slug
            ).first()
        else:
            campaign = None

        # segment from argument has priority on segment from campaign
        if not segment and campaign:
            if campaign.segment:
                segment = campaign.segment

        if segment and not campaign:
            campaign = models.DonationCampaign.objects.filter(segment=segment).first()

        if not campaign:
            return Response(
                {"msg": "Campaign not found"}, status=status.HTTP_404_NOT_FOUND
            )

        if email:
            response, response_status = mautic_api.getContactByEmail(email)
            if response_status == 200:
                contacts = response["contacts"]
                if contacts:
                    # user already exists on mautic
                    mautic_id = list(contacts.keys())[0]
                    try:
                        token = contacts[mautic_id]["fields"]["core"]["token"]["value"]
                    except:
                        token = None
                    if not token:
                        # create new subscriber if exists in mautic and its not connected to podpri
                        subscriber = models.Subscriber.objects.create()
                        subscriber.save()
                        response, response_status = subscriber.save_to_mautic(email)
                        mautic_id = subscriber.mautic_id

                else:
                    # user does not exist on mautic, create new
                    subscriber = models.Subscriber.objects.create()
                    subscriber.save()
                    response, response_status = subscriber.save_to_mautic(email)
                    if response_status != 200:
                        return Response({"msg": response}, status=response_status)

                    mautic_id = subscriber.mautic_id

                self.send_donation_confirmation(mautic_id, campaign, transaction_id)
                utils.save_answers(answers, mautic_id)
                return Response({"msg": "Subscribed successfully."})

            else:
                return Response({"msg": response}, status=response_status)

        return Response(
            {"error": "Missing email and/or token."}, status=status.HTTP_409_CONFLICT
        )


class SafeSubscribe(Subscribe):
    """
    Add subscriber od edit subscriptions (with captcha)
    POST:
        see `Subscribe`
        captcha
    """

    def post(self, request, format=None):
        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # check captcha
        captcha_validated = validate_captcha(data.get("captcha", ""))
        if not captcha_validated:
            return Response(
                {"status": "Napačen CAPTCHA odgovor"}, status.HTTP_403_FORBIDDEN
            )

        return super().post(request, format=None)


class ManageSegments(views.APIView):
    """
    POST/DELETE

    /segments/<segment>/contact/?token=<token>&email=<email>
    segment: name of segment
    token: user token
    email: user email
    """

    authentication_classes = [authentication.SubscriberAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, segment, format=None):
        contact_id = request.user.mautic_id
        segment_id = segment
        if not segment_id:
            return Response(
                {"msg": "Segment doesnt exist"}, status=status.HTTP_404_NOT_FOUND
            )

        if contact_id:
            campaign = models.DonationCampaign.objects.filter(
                segment=segment_id
            ).first()
            if not campaign:
                return Response(
                    {"msg": "Campaign not found"}, status=status.HTTP_404_NOT_FOUND
                )
            msg = f"Nova naročnina na novičnik [ {campaign.name} ] {contact_id})"
            send_zulip_msg(msg, "novičnik", "nove naročnine")
            response, response_status = mautic_api.addContactToASegment(
                segment_id, contact_id
            )
            if response_status == 200:
                return Response(response)
            else:
                return Response(response, status=response_status)
        else:
            return Response(
                {"msg": "Subscriber doesnt exist"}, status=status.HTTP_404_NOT_FOUND
            )

    def delete(self, request, segment, format=None):
        contact_id = request.user.mautic_id
        segment_id = segment
        if not segment_id:
            return Response(
                {"msg": "Segment doesnt exist"}, status=status.HTTP_404_NOT_FOUND
            )

        if contact_id:
            response, response_status = mautic_api.removeContactFromASegment(
                segment_id, contact_id
            )
            if response_status == 200:
                return Response(response)
            else:
                return Response({"msg": response}, status=response_status)
        else:
            return Response(
                {"msg": "Subscriber doesnt exist"}, status=status.HTTP_404_NOT_FOUND
            )


class Segments(views.APIView):
    authentication_classes = [authentication.SubscriberAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, format=None):
        response, response_status = mautic_api.getSegments()
        if response_status == 200:
            return Response(
                {"segments": [value for id, value in response["lists"].items()]}
            )
        else:
            return Response({"msg": response}, status=response_status)


class UserSegments(views.APIView):
    authentication_classes = [authentication.SubscriberAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, format=None):
        segment = None
        contact_id = request.user.mautic_id
        response, response_status = mautic_api.getSegmentsOfContact(contact_id)
        campaign_slug = request.GET.get("campaign", None)
        campaign = models.DonationCampaign.objects.filter(slug=campaign_slug).first()
        if campaign:
            segment = campaign.segment
            donation_campagin_data = serializers.DonationCampaignSerializer(
                campaign
            ).data
        else:
            donation_campagin_data = None

        if response_status == 200:
            segments = response["lists"]
            if segments:
                return Response(
                    {
                        "segments": [
                            value
                            for id, value in segments.items()
                            if not segment or segment == value["id"]
                        ],
                        "campaign": donation_campagin_data,
                    }
                )
            else:
                return Response({"segments": [], "campaign": donation_campagin_data})
        else:
            return Response({"msg": response}, status=response_status)


class UserSubscriptions(views.APIView):
    authentication_classes = [authentication.SubscriberAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, format=None):
        user = request.user
        subscriptions = user.subscriptions.filter(is_active=True)
        return Response(
            serializers.SubscriptionSerializer(subscriptions, many=True).data
        )


class DeleteAllUserData(views.APIView):
    authentication_classes = [authentication.SubscriberAuthentication]
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, format=None):
        user = request.user
        if user.subscriptions.filter(is_active=True).exists():
            response, response_status = mautic_api.getSegmentsOfContact(user.mautic_id)
            if response_status == 200:
                segments = response["lists"]
                if segments:
                    for id, value in segments.items():
                        response, response_status = (
                            mautic_api.removeContactFromASegment(id, user.mautic_id)
                        )
            else:
                return Response(
                    {"error": "Missing email and/or token."},
                    status=status.HTTP_409_CONFLICT,
                )
        else:
            mautic_api.deleteContact(user.mautic_id)
            user.delete()
        return Response(status=204)


class DonationsStats(views.APIView):
    def get(self, request):
        return Response(
            {
                "donations": models.Transaction.objects.filter(
                    created__gte=datetime(day=1, month=12, year=2020)
                ).count(),
                "collected": sum(
                    models.Transaction.objects.filter(
                        created__gte=datetime(day=1, month=12, year=2020).values_list(
                            "amount", flat=True
                        )
                    )
                ),
                "max-donation": max(
                    models.Transaction.objects.filter(
                        created__gte=datetime(day=1, month=12, year=2020).values_list(
                            "amount", flat=True
                        )
                    )
                ),
            }
        )


class ImageViewSet(
    mixins.RetrieveModelMixin,
    mixins.ListModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    lookup_field = "token"
    queryset = models.Image.objects.filter(
        created__gte=datetime(day=1, month=12, year=2020)
    )
    serializer_class = serializers.ImageSerializer


class AgrumentMailApiView(views.APIView):
    def post(self, request):
        if settings.AGRUM_TOKEN != request.META.get("HTTP_AUTHORIZATION", None):
            return Response({"msg": "You have no permissions for do that."}, status=403)

        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        short_url_response = requests.get(
            "https://djnd.si/yomamasofat/?fatmama=%s" % data["url"]
        )
        if short_url_response:

            email_id = int(data.get("email_template_id", 227))  # or 228

            # get tempalte of email
            response, response_status = mautic_api.getEmail(email_id)

            # make changes in email
            content = response["email"]["customHtml"]
            content = content.replace("{content}", data["content_html"])
            content = content.replace("{image}", data["image_url"])
            content = content.replace("{short_url}", short_url_response.text)

            content = content.replace("{source_name}", data.get("image_source", ""))
            content = content.replace("{source_url}", data.get("image_source_url", ""))

            # create new email
            response, response_status = mautic_api.createEmail(
                "Agrument: " + data["title"],
                data["title"],
                data["title"],
                customHtml=content,
                emailType="list",
                description="Agrument",
                assetAttachments=None,
                template="brienz",
                category=14,  # 14 is agrument category
                lists=[6],  # 5 is test segment, 6 is agrument segment
                fromAddress="agrument@posta.danesjenovdan.si",
                fromName="Agrument",
                replyToAddress="agrument@danesjenovdan.si",
                isPublished=True,
            )
            if response_status == 200:
                new_email_id = response["email"]["id"]

                if response_status == 200:
                    # print(mautic_api.sendEmail(42, 315, {
                    #    'tokens': {
                    #        "content": data['content_html'],
                    #        "image": data['image_url'],
                    #        "short_url": short_url_response.text
                    #    }
                    # }))
                    print(mautic_api.sendEmailToSegment(new_email_id, {}))
                else:
                    return Response({"msg": "cannot send email"}, status=409)
            else:
                return Response({"msg": "cannot send email"}, status=409)
        return Response({"msg": "sent"})


class DonationCampaignStatistics(views.APIView):
    """
    GET get statistics of campaign
    """

    authentication_classes = [authentication.SubscriberAuthentication]

    def get(self, request, campaign_id=0):
        donation_campaign = get_object_or_404(models.DonationCampaign, pk=campaign_id)
        donations = donation_campaign.donations.filter(is_paid=True)
        return Response(
            {
                "donation-amount": sum([d.get_amount() for d in donations]),
                "donation-count": donations.count(),
            }
        )


class DonationCampaignInfo(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    lookup_field = "slug"
    serializer_class = serializers.DonationCampaignSerializer
    queryset = models.DonationCampaign.objects.all()


class DonationCampaignBraintreeNonce(views.APIView):
    def get(self, request, campaign="danes-je-nov-dan"):
        # check captcha
        captcha_validated = validate_captcha(request.GET.get("captcha", ""))
        if not captcha_validated:
            return Response(
                {"status": "Napačen CAPTCHA odgovor"}, status.HTTP_403_FORBIDDEN
            )
        donation_campaign = get_object_or_404(models.DonationCampaign, slug=campaign)
        response_obj = payment.client_token(donation_campaign, None)
        one_time_uid = models.OneTimeUID.objects.create(
            customer_id=response_obj["customer_id"]
        )
        response_obj["uid"] = one_time_uid.uid
        return Response(response_obj)


class GenericDonationCampaignQRCode(views.APIView):
    def get(self, request, campaign=""):
        donation_campaign = get_object_or_404(models.DonationCampaign, slug=campaign)

        if not donation_campaign.has_upn:
            return Response(
                {"msg": "Invalid campaign."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        donation_amount = request.GET.get("amount", "0")
        try:
            donation_amount = float(donation_amount)
        except:
            donation_amount = 0

        if donation_amount <= 0:
            return Response(
                {"msg": "Invalid amount."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if not donation_campaign.iban:
                return Response({"upn_qr_code": "invalid-iban"})
            iban = donation_campaign.iban
            qr_code = generate_upnqr_svg(
                to_name=iban.company_name,
                to_address1=iban.address_1,
                to_address2=iban.address_2,
                iban=iban.iban,
                purpose=(
                    donation_campaign.upn_name
                    if donation_campaign.upn_name
                    else "Donacija"
                ),
                reference="SI00 11" + str(donation_campaign.id).zfill(8),
                amount=donation_amount,
                include_xml_declaration=True,
            )
            return Response({"upn_qr_code": qr_code})
        except UPNQRException as e:
            capture_exception(e)
            return Response(
                {"msg": "Cannot generate QR code."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class GenericDonationCampaign(views.APIView):
    """
    GET get client token and donation specifics

    POST json data:
     - nonce
     - amount
     - name
     - mailing
     - address
     - payment_type
    """

    authentication_classes = [authentication.SubscriberAuthentication]

    def post(self, request, campaign=""):
        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        nonce = data.get("nonce", None)
        uid = data.get("uid", None)
        amount = data.get("amount", None)
        name = data.get("name", "")
        phone_number = data.get("phone_number", None)
        customer_id = data.get("customer_id", "")
        payment_type = data.get("payment_type", "braintree")
        referrer = data.get("referrer", "")

        donation_campaign = get_object_or_404(models.DonationCampaign, slug=campaign)

        braintree_gateway = payment.get_gateway_from_campaign(donation_campaign)

        # if no amount deny
        if not amount:
            return Response(
                {"msg": "Missing amount."}, status=status.HTTP_400_BAD_REQUEST
            )

        if payment_type == "braintree":
            if not customer_id:
                return Response(
                    {"msg": "Missing customer_id."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not uid:
                return Response(
                    {"msg": "Invalid uid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # verify one-time UID
            try:
                one_time_uid = models.OneTimeUID.objects.get(
                    uid=uid, customer_id=customer_id, used=False
                )
            except models.OneTimeUID.DoesNotExist:
                return Response(
                    {"msg": "Invalid uid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            one_time_uid.used = True
            one_time_uid.save()

            # check if campaign supports braintree payments
            if not donation_campaign.has_braintree:
                return Response(
                    {"msg": "This campaign does not support braintree payments."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not nonce:
                return Response(
                    {"msg": "Missing nonce."}, status=status.HTTP_400_BAD_REQUEST
                )

            result = payment.pay_bt_3d(
                braintree_gateway,
                nonce,
                float(amount),
                taxExempt=True,
                description=donation_campaign.name,
                campaign=donation_campaign.name,
                merchant_account_id=donation_campaign.braintree_merchant_account_id,
            )
            if result.is_success:
                transaction_id = result.transaction.id
                payment_instrument_type = result.transaction.payment_instrument_type
                if payment_instrument_type == "paypal_account":
                    payment_method = "braintree-paypal"
                else:
                    payment_method = "braintree"
                # create donation and image object without subscriber
                donation = models.Transaction(
                    amount=amount,
                    nonce=nonce,
                    campaign=donation_campaign,
                    transaction_id=transaction_id,
                    payment_method=payment_method,
                    account=donation_campaign.braintree_api.account,
                    referrer=referrer,
                    transaction_timestamp=datetime.now(),
                )
                donation.save()

            else:
                try:
                    code = result.transaction.processor_response_code
                    text = result.transaction.processor_response_text
                    deep_mgs = f" {code}: {text}"
                    capture_message(deep_mgs)
                except:
                    deep_mgs = ""
                return Response(
                    {"msg": f"{result.message}{deep_mgs}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif payment_type == "flik":
            flik_api = donation_campaign.flik_api
            flik_auth_e_commerce = flik.FlikAuth(
                api_key=flik_api.api_key,
                shared_secret=flik_api.shared_secret,
                username=flik_api.username,
                password=flik_api.password,
            )
            donation = models.Transaction(
                amount=amount,
                nonce=nonce,
                campaign=donation_campaign,
                account=flik_api.account,
                payment_method=payment_type,
                is_paid=False,
                referrer=referrer,
                transaction_timestamp=datetime.now(),
            )
            donation.save()
            if phone_number:
                phone_number = normalize_phone_number(phone_number)
            flik_response = flik.initialize_payment(
                transaction_id=donation.id,
                amount="{:.2f}".format(amount),
                description=donation_campaign.upn_name,
                shopper_locale="sl",
                customer_ip=utils.get_client_ip(request),
                success_url=f"{settings.FRONTEND_URL}/{donation_campaign.slug}/doniraj/hvala?transaction_id={donation.id}",
                error_url=f"{settings.FRONTEND_URL}/{donation_campaign.slug}/doniraj/napaka",
                cancel_url=f"{settings.FRONTEND_URL}/{donation_campaign.slug}/doniraj/napaka",
                callback_url=f"{settings.BASE_URL}/api/flik-callback/",
                flik_auth=flik_auth_e_commerce,
                phone_number=phone_number,
            )
            if flik_response.success:
                donation.reference = flik_response.purchase_id
                donation.save()
                if flik_response.return_type == "REDIRECT":
                    return Response({"redirect_url": flik_response.redirect_url})
                else:
                    return Response(
                        {
                            "msg": "Dobil si navodila za plačilo preko Flika.",
                            "transaction_id": donation.id,
                        }
                    )
            else:
                return Response({"error": "Payment data not created"}, status=400)

        try:
            name = name.split(" ")[0]
        except:
            pass

        msg = f"Dinozaverka nam je podarila {payment_type} donacijo za [ { donation_campaign.name } ] v višini: {donation.amount}"
        send_zulip_msg(msg, "podpri", "nove donacije")
        for hook in donation_campaign.notification_hooks.all():
            hook.send_notification_hook({"transaction": donation})

        response = {
            "msg": "Thanks <3",
            "transaction_id": donation.id,
        }

        return Response(response)


class GenericCampaignSubscription(views.APIView):
    """
    GET get client token

    POST json data:
     - nonce
     - amount
     - email
     - name
     - mailing
     - address
     - customer_id
    """

    authentication_classes = [authentication.SubscriberAuthentication]

    def get(self, request, campaign=""):
        customer_id = request.GET.get("customer_id", None)
        email = request.GET.get("email", None)
        subscriber = None

        # check captcha
        captcha_validated = validate_captcha(request.GET.get("captcha", ""))
        if not captcha_validated:
            return Response(
                {"status": "Napačen CAPTCHA odgovor"}, status.HTTP_403_FORBIDDEN
            )

        if email and not customer_id:
            # get user with this email from mautic
            response, response_status = mautic_api.getContactByEmail(email)
            if response_status == 200:
                contacts = response["contacts"]
                if contacts:
                    # subscriber exists on mautic
                    mautic_id = list(contacts.keys())[0]
                    subscriber = models.Subscriber.objects.filter(
                        mautic_id=mautic_id
                    ).first()
                    if subscriber and subscriber.customer_id:
                        customer_id = subscriber.customer_id
                    elif subscriber and not subscriber.token:
                        # update token
                        token = contacts[mautic_id]["fields"]["core"]["token"]["value"]
                        if token:
                            subscriber.token = token
                            subscriber.save()
                    elif subscriber:
                        pass
                    else:
                        capture_message(
                            f"Subscriber is in mautic but is not in podpri. mautic_id: {mautic_id}"
                        )
                else:
                    # create new subscriber if not exists on mautic
                    subscriber = models.Subscriber.objects.create()
                    subscriber.save()
                    subscriber.save_to_mautic(email)

        if customer_id and not subscriber:
            subscriber = models.Subscriber.objects.filter(customer_id=customer_id)
            if subscriber:
                subscriber = subscriber[0]
            else:
                subscriber = None

        donation_campaign = get_object_or_404(models.DonationCampaign, slug=campaign)
        donation_obj = serializers.DonationCampaignSerializer(donation_campaign).data
        if donation_campaign.has_braintree_subscription:
            donation_obj.update(payment.client_token(donation_campaign, subscriber))
            one_time_uid = models.OneTimeUID.objects.create(
                customer_id=donation_obj["customer_id"]
            )
            donation_obj["uid"] = one_time_uid.uid

        return Response(donation_obj)

    def post(self, request, campaign=""):
        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        nonce = data.get("nonce", None)
        uid = data.get("uid", None)
        amount = data.get("amount", None)
        email = data.get("email", None)
        name = data.get("name", "")
        answers = data.get("answers", [])
        address = data.get("address", "")
        customer_id = data.get("customer_id", "")
        payment_type = data.get("payment_type", "braintree")
        referrer = data.get("referrer", "")

        donation_campaign = get_object_or_404(models.DonationCampaign, slug=campaign)

        # get user with this email from mautic
        response, response_status = mautic_api.getContactByEmail(email)
        if response_status == 200:
            contacts = response["contacts"]
        else:
            # something went wrong with mautic, return
            return Response({"msg": response}, status=response_status)

        print(contacts)
        mautic_id = None
        if contacts:
            # subscriber exists on mautic
            mautic_id = list(contacts.keys())[0]
            subscriber = models.Subscriber.objects.filter(mautic_id=mautic_id)
            if subscriber:
                subscriber = subscriber[0]
                if customer_id:
                    if not subscriber.customer_id:
                        subscriber.customer_id = customer_id
                    elif subscriber.customer_id != customer_id:
                        capture_message(
                            f"Subscriber [mautic_id: {mautic_id}] ima drugačen customer_id: {subscriber.customer_id} kot je prišel v request customer_id: {customer_id} "
                        )
                        subscriber.customer_id = customer_id

                subscriber.name = name
                subscriber.address = address
                subscriber.save()
            else:
                if customer_id:
                    subscriber = models.Subscriber.objects.get(customer_id=customer_id)
                    subscriber.mautic_id = mautic_id
                    subscriber.save()
                else:
                    capture_message(
                        f"User obstaja na mauticu a ni shranjen kot Subscriber. mautic_id: {mautic_id}"
                    )
                    return Response({"msg": "WTF"}, status=status.HTTP_400_BAD_REQUEST)

        else:
            # subscriber does not exist on mautic
            if customer_id:
                subscriber, created = models.Subscriber.objects.get_or_create(
                    customer_id=customer_id
                )
                subscriber.name = name
                subscriber.address = address
            else:
                subscriber = models.Subscriber.objects.create(
                    name=name, address=address
                )
            subscriber.save()
            response, response_status = subscriber.save_to_mautic(email)
            if response_status != 200:
                # something went wrong with saving to mautic, abort
                capture_message(
                    f"Mautic se je odzval z {response_status} ob shranjevanju userja. User: {email} subscriber_id: {subscriber.id}"
                )
                return Response({"msg": response}, status=response_status)
            mautic_id = subscriber.mautic_id

        # save questions and answers. For example add to newsletter
        utils.save_answers(answers, mautic_id)

        if payment_type == "braintree":
            if not customer_id:
                return Response(
                    {"msg": "Missing customer_id."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not uid:
                return Response(
                    {"msg": "Invalid uid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # verify one-time UID
            try:
                one_time_uid = models.OneTimeUID.objects.get(
                    uid=uid, customer_id=customer_id, used=False
                )
            except models.OneTimeUID.DoesNotExist:
                return Response(
                    {"msg": "Invalid uid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            one_time_uid.used = True
            one_time_uid.save()

            # check if campaign supports braintree payments
            if not donation_campaign.has_braintree_subscription:
                return Response(
                    {"msg": "This campaign does not support braintree payments."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not nonce:
                return Response(
                    {"msg": "Missing nonce."}, status=status.HTTP_400_BAD_REQUEST
                )

            braintree_gateway = payment.get_gateway_from_campaign(donation_campaign)
            # create and save subscription if success
            result = payment.create_subscription(
                braintree_gateway,
                nonce,
                subscriber,
                donation_campaign,
                costum_price=amount,
                merchant_account_id=donation_campaign.braintree_merchant_account_id,
            )
            if result.is_success:
                # create donation without subscriber
                donation = models.Subscription(
                    amount=amount,
                    subscriber=subscriber,
                    subscription_id=result.subscription.id,
                    campaign=donation_campaign,
                    token=nonce,
                    account=donation_campaign.braintree_api.account,
                    type="braintree-subscription",
                    is_active=True,
                    referrer=referrer,
                )
                donation.save()
                if donation_campaign.bt_subscription_email_template:
                    response, response_status = mautic_api.sendEmail(
                        donation_campaign.bt_subscription_email_template,
                        subscriber.mautic_id,
                        {},
                    )
            else:
                try:
                    code = result.transaction.processor_response_code
                    text = result.transaction.processor_response_text
                    deep_mgs = f" {code}:{text}"
                    capture_message(deep_mgs)
                except:
                    deep_mgs = ""
                return Response(
                    {"msg": f"{result.message}{deep_mgs}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif payment_type == "flik":
            if not donation_campaign.has_flik_subscription:
                return Response(
                    {"msg": "This campaign does not support flik payments."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            phone_number = data.get("phone_number", None)
            if not phone_number:
                return Response(
                    {"msg": "Phone number is required for flik payments."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            customer_ip = utils.get_client_ip(request)
            # create subscription object with is_paid false, when we get callback from flik we will set it to true
            subscription = models.Subscription(
                amount=amount,
                subscriber=subscriber,
                campaign=donation_campaign,
                token=f"{customer_ip}|{phone_number}",
                account=donation_campaign.flik_api.account,
                is_active=True,
                type=payment_type,
                referrer=referrer,
            )
            subscription.save()
            try:
                create_flik_request(subscription)
            except Exception as e:
                subscription.is_active = False
                subscription.save()
                capture_exception(e)
                return Response({"msg": "Payment data not created"}, status=400)

        try:
            name = name.split(" ")[0]
        except:
            pass

        return Response(
            {
                "msg": "Thanks <3",
                "subscription_id": (
                    result.subscription.id
                    if payment_type == "braintree"
                    else subscription.id
                ),
                "user_token": subscriber.token,
                "subscription_token": nonce,
                "payment_type": payment_type,
            }
        )


class CancelSubscription(views.APIView):
    """
    POST json data:
     - token
     - customer_id
     - subscription_id
    """

    authentication_classes = [authentication.SubscriberAuthentication]

    def post(self, request):
        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        token = data.get("token", None)
        customer_id = data.get("customer_id", None)
        subscription_id = data.get("subscription_id", None)
        subscription_model_id = data.get("id", None)

        if token:
            subscriber = get_object_or_404(models.Subscriber, token=token)
        elif customer_id:
            subscriber = get_object_or_404(models.Subscriber, customer_id=customer_id)
        else:
            return Response(
                {"msg": "You need to post customer_id or token of user."}, status=409
            )

        if subscription_model_id:
            subscription = get_object_or_404(
                models.Subscription, pk=subscription_model_id
            )
        else:
            subscription = get_object_or_404(
                models.Subscription, subscription_id=subscription_id
            )

        if subscription.subscriber != subscriber:
            return Response(
                {"msg": "You dont have permissions for cancel subscription"}, status=403
            )

        if "braintree" in subscription.type:
            braintree_gateway = payment.get_gateway_from_campaign(subscription.campaign)
            result = payment.cancel_subscription(
                braintree_gateway, subscription.subscription_id
            )
            # print(vars(result))
            if result.is_success:
                # subscription.subscription_id = None
                subscription.is_active = False
                subscription.save()
                return Response({"msg": "subscription canceled"})
            else:
                return Response({"msg": result.message})
        elif "flik" in subscription.type:
            subscription.is_active = False
            subscription.save()
            return Response({"msg": "subscription canceled"})
        else:
            return Response({"msg": "Unknown subscription type"}, status=400)


class BraintreeWebhookApiView(views.APIView):
    def post(self, request, *args, **kwargs):
        data = request.data
        print("Braintree webhook received:")
        print(data)
        bt_signature = data["bt_signature"]
        bt_payload = data["bt_payload"]

        braintree_api = None
        for public_key in payment.get_public_keys_from_signature(bt_signature):
            braintree_api = models.BraintreeApi.objects.filter(
                public_key=public_key
            ).first()
            if braintree_api:
                break

        print(braintree_api)
        if not braintree_api:
            capture_message(
                f"Braintree webhook could not resolve merchant for signature: {bt_signature}"
            )
            return Response(status=400)

        braintree_gateway = payment.get_gateway_from_model(braintree_api)
        webhook_notification = payment.get_hook(
            braintree_gateway, str(bt_signature), bt_payload
        )
        subscription = None

        new_transaction = None
        event = webhook_notification.kind
        try:
            if "subscription" in webhook_notification.subject:
                subscription_id = webhook_notification.subject["subscription"]["id"]
                if (
                    event
                    == braintree.WebhookNotification.Kind.SubscriptionChargedSuccessfully
                ):
                    # webhook returns 20 most recent transactions, first is always most recent transaction
                    for transaction in webhook_notification.subject["subscription"][
                        "transactions"
                    ][:1]:
                        print("create_transaction")
                        subscription = models.Subscription.objects.filter(
                            subscription_id=subscription_id
                        ).first()
                        # if there is a subscription from old donation installation
                        if not subscription:
                            continue

                        transaction_id = transaction["id"]
                        if models.Transaction.objects.filter(
                            transaction_id=transaction_id
                        ).exists():
                            continue
                        try:
                            transaction_timestamp = datetime.strptime(
                                transaction["createdAt"], "%Y-%m-%dT%H:%M:%SZ"
                            )
                        except Exception as e:
                            print(e)
                            print(transaction.keys())
                            transaction_timestamp = datetime.now()

                        new_transaction = models.Transaction(
                            amount=transaction["amount"],
                            subscriber=subscription.subscriber,
                            campaign=subscription.campaign,
                            transaction_id=transaction_id,
                            account=subscription.account,
                            payment_method="braintree-subscription",
                            subscription=subscription,
                            is_paid=True,
                            referrer=subscription.referrer,
                            transaction_timestamp=transaction_timestamp,
                        )
                        new_transaction.save()
                        if subscription.campaign.subscription_charged_successfully:
                            response, response_status = mautic_api.sendEmail(
                                subscription.campaign.subscription_charged_successfully,
                                subscription.subscriber.mautic_id,
                                {},
                            )
                        else:
                            capture_message(
                                f"Campaign {subscription.campaign.name} has empty subscription_charged_successfully. Email notificaiton was not sent."
                            )
                        if subscription.campaign.web_hook_url:
                            requests.post(
                                subscription.campaign.web_hook_url,
                                json={
                                    "amount": transaction["amount"],
                                    "subscription_id": subscription_id,
                                    "customer_id": subscription.subscriber.customer_id,
                                    "kind": "subscription_charged_successfully",
                                },
                            )

                elif (
                    event
                    == braintree.WebhookNotification.Kind.SubscriptionChargedUnsuccessfully
                ):
                    subscription_id = webhook_notification.subject["subscription"]["id"]
                    subscription = models.Subscription.objects.filter(
                        subscription_id=subscription_id
                    ).first()
                    # if there is a subscription from old donation installation
                    if not subscription:
                        return Response(status=204)

                    campagin = subscription.campaign

                    if campagin.charged_unsuccessfully_email:
                        response, response_status = mautic_api.sendEmail(
                            campagin.charged_unsuccessfully_email,
                            subscription.subscriber.mautic_id,
                            {},
                        )
                    if subscription.campaign.web_hook_url:
                        requests.post(
                            subscription.campaign.web_hook_url,
                            json={
                                "subscription_id": subscription_id,
                                "customer_id": subscription.subscriber.customer_id,
                                "kind": "subscription_charged_unsuccessfully",
                            },
                        )
                    for transaction in webhook_notification.subject["subscription"][
                        "transactions"
                    ][:1]:
                        try:
                            transaction_timestamp = datetime.strptime(
                                transaction["createdAt"], "%Y-%m-%dT%H:%M:%SZ"
                            )
                        except Exception as e:
                            print(e)
                            print(transaction.keys())
                            transaction_timestamp = datetime.now()
                        new_transaction = models.Transaction(
                            amount=transaction["amount"],
                            subscriber=subscription.subscriber,
                            campaign=campagin,
                            transaction_id=transaction["id"],
                            payment_method="braintree-subscription",
                            is_paid=False,
                            account=subscription.account,
                            referrer=subscription.referrer,
                            transaction_timestamp=transaction_timestamp,
                        )

                elif event == braintree.WebhookNotification.Kind.SubscriptionCanceled:
                    print("Braintree cancel subscription webhook")
                    subscription_id = webhook_notification.subject["subscription"]["id"]
                    subscription = models.Subscription.objects.filter(
                        subscription_id=subscription_id
                    ).first()
                    # if there is a subscription from old donation installation
                    if not subscription:
                        return Response(status=204)

                    subscription.is_active = False
                    subscription.save()
                    campagin = subscription.campaign
                    if campagin.subscription_canceled_email:
                        response, response_status = mautic_api.sendEmail(
                            campagin.subscription_canceled_email,
                            subscription.subscriber.mautic_id,
                            {},
                        )
                    if subscription.campaign.web_hook_url:
                        requests.post(
                            subscription.campaign.web_hook_url,
                            json={
                                "subscription_id": subscription_id,
                                "customer_id": subscription.subscriber.customer_id,
                                "kind": "subscription_canceled",
                            },
                        )
            elif "disbursement" in webhook_notification.subject:
                if event == braintree.WebhookNotification.Kind.Disbursement:
                    print("Braintree disbursement webhook")
                    print(webhook_notification.subject)
                    disbursement = webhook_notification.subject.get("disbursement", {})
                    disbursement_date = disbursement.get(
                        "disbursementDate"
                    ) or disbursement.get("disbursement_date")

                    disbursement_timestamp = None
                    if isinstance(disbursement_date, datetime):
                        disbursement_timestamp = disbursement_date
                    elif isinstance(disbursement_date, str):
                        for dt_format in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
                            try:
                                parsed = datetime.strptime(disbursement_date, dt_format)
                                if dt_format == "%Y-%m-%d":
                                    parsed = datetime.combine(
                                        parsed.date(), datetime.min.time()
                                    )
                                disbursement_timestamp = parsed
                                break
                            except ValueError:
                                continue

                    transaction_ids = disbursement.get(
                        "transactionIds"
                    ) or disbursement.get("transaction_ids", [])
                    for transaction in transaction_ids:
                        transaction_obj = models.Transaction.objects.filter(
                            transaction_id=transaction
                        ).first()
                        if transaction_obj:
                            transaction_obj.disbursement_timestamp = (
                                disbursement_timestamp or datetime.now()
                            )
                            transaction_obj.save()
            else:
                print("Unhandled webhook subject")
                print(webhook_notification.subject)

        except Exception as e:
            print(e)
            capture_exception(e)
            details = "UNKNOWN?"
            proj = None
            return Response(status=500)

        if subscription:
            msg = f':bell:  Event "{event}" was triggered on braintree. {subscription.campaign.name} -> {subscription.amount} {subscription.subscription_id}'
            send_zulip_msg(msg, "podpri", "nove donacije")
            if (
                event
                == braintree.WebhookNotification.Kind.SubscriptionChargedSuccessfully
                and new_transaction
            ):
                for hook in subscription.campaign.notification_hooks.all():
                    hook.send_notification_hook({"transaction": new_transaction})

        return Response(status=204)


class SendEmailApiView(GetOrAddSubscriber):
    """
    POST json data:
     - email
     - email_template_id

    Authorization:
        athorization token
    """

    def post(self, request, campaign_id=0):
        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = data.get("email", None)
        email_template_id = data.get("email_template_id", None)
        token = request.META.get("HTTP_AUTHORIZATION")
        if token not in [settings.EMAIL_TOKEN, settings.AGRUM_TOKEN]:
            return Response(
                {"msg": "You dont have permissions for send emails"}, status=403
            )
        if not email or not email_template_id:
            return Response({"msg": "Try again"}, status=status.HTTP_400_BAD_REQUEST)
        user_mautic_id = self.get_subscriber_id(email)
        mautic_api.sendEmail(email_template_id, user_mautic_id, {})
        return Response({"msg": "mail sent"})


class SendEditEmail(views.APIView):
    """
    POST json data:
     - email
     - captcha
    """

    def get_subscriber_id(self, email):
        response, response_status = mautic_api.getContactByEmail(email)
        if response_status != 200:
            return None
        if "contacts" not in response:
            return None
        contacts = response["contacts"]
        if not contacts or type(contacts) != dict:
            return None
        keys = list(contacts.keys())
        if len(keys) == 0:
            return None
        return keys[0]

    def post(self, request, edit_type):
        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email_template_ids = {
            "newsletters": 991,
            "subscriptions": 992,
        }
        email_template_id = email_template_ids.get(edit_type, None)
        if not email_template_id:
            return Response(
                {"msg": "Invalid edit type"}, status=status.HTTP_400_BAD_REQUEST
            )

        # check captcha
        captcha_validated = validate_captcha(data.get("captcha", ""))
        if not captcha_validated:
            return Response(
                {"status": "Napačen CAPTCHA odgovor"}, status.HTTP_403_FORBIDDEN
            )

        email = data.get("email", None)
        if not email or type(email) != str or "@" not in email:
            return Response(
                {"msg": "Invalid email"}, status=status.HTTP_400_BAD_REQUEST
            )

        mautic_id = self.get_subscriber_id(email)
        if not mautic_id:
            return Response(
                {"msg": "Unknown email"}, status=status.HTTP_400_BAD_REQUEST
            )

        mautic_api.sendEmail(email_template_id, mautic_id, {})
        return Response({"msg": "mail sent"})


class CreateAndSendMailApiView(views.APIView):
    def post(self, request):
        data = request.data

        if not isinstance(data, dict):
            return Response(
                {"error": "Invalid data format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if settings.AGRUM_TOKEN != request.META.get("HTTP_AUTHORIZATION", None):
            return Response({"msg": "You have no permissions for do that."}, status=403)

        email_data = {
            "name": data["title"],
            "title": data["title"],
            "subject": data["title"],
            "customHtml": data["content"],
            "emailType": "list",
            "description": data["description"],
            "assetAttachments": None,
            "template": None,
            "lists": data["segments"],
            "isPublished": True,
        }

        if "fromName" in data.keys():
            email_data.update(fromName=data["fromName"])

        if "fromAddress" in data.keys():
            email_data.update(fromAddress=data["fromAddress"])

        if "replyToAddress" in data.keys():
            email_data.update(replyToAddress=data["replyToAddress"])

        # create new email
        response, response_status = mautic_api.createEmail(**email_data)
        if response_status == 200:
            new_email_id = response["email"]["id"]

            if response_status == 200:
                # print(mautic_api.sendEmail(42, 315, {
                #    'tokens': {
                #        "content": data['content_html'],
                #        "image": data['image_url'],
                #        "short_url": short_url_response.text
                #    }
                # }))
                print(mautic_api.sendEmailToSegment(new_email_id, {}))
            else:
                return Response({"msg": "cannot send email"}, status=409)
        else:
            return Response({"msg": response}, status=409)
        return Response({"msg": "sent"})


class FlikCallback(views.APIView):
    def post(self, request):
        print(request.data)
        flik_result_response = flik.get_payment_result(request.data)
        flik_payment = models.Transaction.objects.filter(
            reference=flik_result_response.purchase_id
        ).first()
        if flik_payment and flik_result_response.purchase_id:
            subscription = flik_payment.subscription
            if (
                flik_result_response.status == "success"
                and "flik" in flik_payment.payment_method
            ):
                flik_payment.is_paid = True
                flik_payment.transaction_timestamp = datetime.now()
                flik_payment.disbursement_timestamp = datetime.now()
                flik_payment.save()
                if subscription:
                    trans_count = subscription.transactions.filter(is_paid=True).count()
                    msg = f"Dinozaverka nam je podarila {trans_count}. mesečno flik donacijo za [ { flik_payment.campaign.name } ] v višini: {flik_payment.amount}"
                else:
                    msg = f"Dinozaverka nam je podarila flik donacijo za [ { flik_payment.campaign.name } ] v višini: {flik_payment.amount}"
                send_zulip_msg(msg, "podpri", "nove donacije")
                for hook in flik_payment.campaign.notification_hooks.all():
                    hook.send_notification_hook({"transaction": flik_payment})
            elif flik_result_response.status == "refund":
                flik_payment.is_paid = False
                flik_payment.save()
            elif flik_payment.payment_method == "flik-subscription":
                subscription.is_active = False
                subscription.save()
                if int(flik_result_response.code) == 2002:  # Customer Cancelled
                    email_template_id = (
                        subscription.campaign.flik_subscription_cancelled_email_template
                    )
                elif int(flik_result_response.code) == 2012:  # Payment timed out
                    email_template_id = (
                        subscription.campaign.flik_subscription_timeout_email_template
                    )
                else:
                    email_template_id = None

                if email_template_id:
                    mautic_api.sendEmail(
                        email_template_id, subscription.subscriber.mautic_id, {}
                    )
        else:
            return HttpResponse("Not OK", status=400)
        return HttpResponse("OK", status=200)
