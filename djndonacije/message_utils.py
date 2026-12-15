import zulip
from django.conf import settings

if settings.ZULIP_API_KEY and settings.ZULIP_EMAIL and settings.ZULIP_SITE:
    zc = zulip.Client(
        config_file=None,
        site=settings.ZULIP_SITE,
        api_key=settings.ZULIP_API_KEY,
        email=settings.ZULIP_EMAIL,
    )


def send_zulip_msg(message, channel, topic):
    if settings.ZULIP_API_KEY and settings.ZULIP_EMAIL and settings.ZULIP_SITE:
        try:
            zc.send_message(
                {
                    "type": "channel",
                    "to": channel,
                    "topic": topic,
                    "content": message,
                }
            )
        except Exception as e:
            # TODO send sentry error
            print(e)
