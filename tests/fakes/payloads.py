"""JSON-ready Discord payloads. IDs on the wire are strings."""

import datetime

EPOCH = datetime.datetime(2015, 1, 1, tzinfo=datetime.timezone.utc)


def snowflake(at):
    """Return a snowflake as a string for a datetime or Unix time in seconds."""
    if not isinstance(at, datetime.datetime):
        at = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
    return str(((at - EPOCH) // datetime.timedelta(milliseconds=1)) << 22)


def _timestamp(id):
    return (EPOCH + datetime.timedelta(milliseconds=int(id) >> 22)).isoformat()


def user(id, **overrides):
    return dict(id=str(id), username='user', discriminator='0', global_name=None, avatar=None, **{}) | overrides


def member(id, **overrides):
    return dict(user=user(id), roles=[], joined_at=_timestamp(id), deaf=False, mute=False, flags=0) | overrides


def role(id, **overrides):
    return (
        dict(
            id=str(id),
            name='@everyone',
            color=0,
            colors=dict(primary_color=0, secondary_color=None, tertiary_color=None),
            hoist=False,
            position=0,
            permissions='0',
            managed=False,
            mentionable=False,
            flags=0,
        )
        | overrides
    )


def channel(id, **overrides):
    return dict(id=str(id), type=0, name='channel', position=0, permission_overwrites=[]) | overrides


def thread(id, **overrides):
    return channel(
        id,
        **(
            dict(
                type=11,
                parent_id='1',
                owner_id='1',
                message_count=0,
                member_count=1,
                thread_metadata=dict(
                    archived=False, auto_archive_duration=1440, archive_timestamp=_timestamp(id), locked=False
                ),
            )
            | overrides
        ),
    )


def guild(id, **overrides):
    return (
        dict(
            id=str(id),
            name='guild',
            icon=None,
            splash=None,
            discovery_splash=None,
            owner_id='1',
            afk_channel_id=None,
            afk_timeout=300,
            verification_level=0,
            default_message_notifications=0,
            explicit_content_filter=0,
            roles=[role(id)],
            emojis=[],
            features=[],
            mfa_level=0,
            application_id=None,
            system_channel_id=None,
            system_channel_flags=0,
            rules_channel_id=None,
            vanity_url_code=None,
            description=None,
            banner=None,
            premium_tier=0,
            preferred_locale='en-US',
            public_updates_channel_id=None,
            nsfw_level=0,
            stickers=[],
            premium_progress_bar_enabled=False,
            safety_alerts_channel_id=None,
            incidents_data=None,
            joined_at=_timestamp(id),
            large=False,
            unavailable=False,
            member_count=1,
            voice_states=[],
            members=[member(1)],
            channels=[],
            threads=[],
            presences=[],
            stage_instances=[],
            guild_scheduled_events=[],
            soundboard_sounds=[],
        )
        | overrides
    )


def unavailable_guild(id, **overrides):
    return dict(id=str(id), unavailable=True) | overrides


def message(id, **overrides):
    return (
        dict(
            id=str(id),
            channel_id='1',
            author=user(1),
            content='',
            timestamp=_timestamp(id),
            edited_timestamp=None,
            tts=False,
            mention_everyone=False,
            mentions=[],
            mention_roles=[],
            attachments=[],
            embeds=[],
            pinned=False,
            type=0,
        )
        | overrides
    )


def voice_state(id, **overrides):
    return (
        dict(
            channel_id=None,
            user_id=str(id),
            session_id='session',
            deaf=False,
            mute=False,
            self_deaf=False,
            self_mute=False,
            self_video=False,
            suppress=False,
            request_to_speak_timestamp=None,
        )
        | overrides
    )


def application(id, **overrides):
    return (
        dict(
            id=str(id),
            name='app',
            icon=None,
            description='',
            bot_public=True,
            bot_require_code_grant=False,
            verify_key='0' * 64,
            team=None,
            flags=0,
            owner=user(1),
        )
        | overrides
    )


def interaction(id, **overrides):
    return (
        dict(
            id=str(id),
            application_id='1',
            type=2,
            data=dict(id='1', name='command', type=1),
            user=user(1),
            channel=channel(1, type=1),
            channel_id='1',
            token='token',
            version=1,
            app_permissions='0',
            locale='en-US',
            entitlements=[],
            authorizing_integration_owners={'1': '1'},
            context=1,
            attachment_size_limit=10485760,
        )
        | overrides
    )
