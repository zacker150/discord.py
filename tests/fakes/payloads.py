"""JSON-ready Discord payloads. IDs on the wire are strings."""

import datetime
import functools
import json
import math
from pathlib import Path
import re
from typing import Callable

SCHEMA = json.loads(Path(__file__).with_name('schema.json').read_text())
_FIELDS = SCHEMA['objects']
_ENUMS = SCHEMA['enums']

_ALIASES = {
    'member': 'guild_member',
    'thread': 'channel',
    'voice_state_update': 'voice_state',
    'interaction_create': 'interaction',
    'resolved': 'resolved_data',
    'messages': 'message',
    'tag': 'forum_tag',
    'collectibles': 'collectible',
    'message_sticker_item': 'sticker_item',
    'presence': 'presence_update',
    'interaction_resource': 'interaction_callback_resource',
    'activity_instance_resource': 'interaction_callback_activity_instance_resource',
}
_PRIMITIVES = {
    'string': (str,),
    'boolean': (bool,),
    'int': (int,),
    'integer': (int,),
    'float': (int, float),
    'integer or string': (int, str),
    'string, integer, double, or boolean': (str, int, float, bool),
    'application event webhook status': (int,),
    'interaction type': (int,),
    'interaction context type': (int,),
    'base theme': (int,),
    'string (can be null only in reaction emoji objects)': (str,),
}
# These resources have separate pages outside this set of field tables.
_OPAQUE = {
    'team',
    'poll',
    'entitlement',
    'stage_instance',
    'guild_scheduled_event',
    'soundboard_sound',
    'component',
    'component_interaction_response',
    'message_component',
    'object',
}


def _require(ok, path, expected):
    if not ok:
        raise ValueError(f'{path}: expected {expected}')


def _id(value, path):
    _require(
        isinstance(value, str) and re.fullmatch(r'[0-9]{1,20}', value) and int(value) < 2**64,
        path,
        'uint64 snowflake string',
    )


def _date(value, path):
    _require(isinstance(value, str) and 'T' in value, path, 'ISO8601 timestamp')
    try:
        result = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError(f'{path}: expected ISO8601 timestamp') from None
    _require(result.tzinfo is not None, path, 'timestamp with UTC offset')
    return result


def _value(spec, value, path):
    if value is None and (spec.startswith('?') or spec == 'null'):
        return
    spec = spec.lstrip('?')
    if spec in _PRIMITIVES:
        _require(type(value) in _PRIMITIVES[spec] and (type(value) is not float or math.isfinite(value)), path, spec)
    elif spec == 'null':
        raise ValueError(f'{path}: expected null')
    elif spec == 'snowflake':
        _id(value, path)
    elif spec == 'iso8601 timestamp':
        _date(value, path)
    elif spec == 'array':
        _require(isinstance(value, list), path, spec)
    elif spec.startswith('array of two integers'):
        _require(isinstance(value, list) and len(value) == 2 and all(type(i) is int for i in value), path, spec)
    elif spec.startswith('array of '):
        _require(isinstance(value, list), path, spec)
        item = spec[len('array of ') :].split(',')[0]
        item = {
            'snowflakes': 'snowflake',
            'strings': 'string',
            'guild feature strings': 'string',
            'role object ids': 'snowflake',
            'select option values': 'string',
            'buttons': 'activity_buttons',
            'message components': 'message_component',
        }.get(item, item)
        for i, element in enumerate(value):
            _value(item, element, f'{path}[{i}]')
    elif spec.startswith('map of snowflakes to '):
        _require(isinstance(value, dict), path, spec)
        for key, entry in value.items():
            _id(key, path)
            _value(spec.split(' to ')[1], entry, f'{path}.{key}')
            _require(entry.get('id', key) == key, path, 'key equal to object ID')
    elif spec.startswith('dictionary with keys'):
        _require(isinstance(value, dict), path, spec)
        for key, entry in value.items():
            _require(key in {str(i) for i in _ENUMS['application.integration_types_config']}, path, spec)
            if path.endswith('.integration_types_config'):
                _object('application_integration_type_configuration', entry, path + '.' + key)
            else:
                _id(entry, path + '.' + key)
    else:
        _require(isinstance(value, dict), path, spec)
        kind = re.sub(r'^(a |partial )| objects?$', '', spec).replace(' ', '_')
        kind = _ALIASES.get(kind, kind)
        if kind in _OPAQUE:
            return
        if 'interaction_metadata' in kind:
            _require(type(value.get('type')) is int, path + '.type', 'integer')
            kind = {2: 'application_command', 3: 'message_component', 5: 'modal_submit'}.get(
                value.get('type'), 'unknown'
            ) + '_interaction_metadata'
            _require(kind in _FIELDS, path, spec)
        _object(kind, value, path, partial=spec.startswith('partial '))


def _object(kind, data, path, partial=False):
    _require(isinstance(data, dict), path, kind)
    fields = _FIELDS[kind]
    if kind == 'interaction':
        _require(type(data.get('type')) is int, path + '.type', 'integer')
    base = {'message_create': 'message', 'guild_create': 'guild'}.get(kind, kind)
    for name, spec in fields.items():
        key = name.rstrip('?')
        field = path + '.' + key
        if key not in data:
            _require(partial or name.endswith('?'), field, 'required field')
            continue
        value = data[key]
        if kind == 'interaction' and key == 'data':
            spec = {
                2: 'application command data',
                3: 'message component data',
                4: 'application command data',
                5: 'modal submit data',
            }.get(data.get('type'), 'object')
        if kind == 'presence_update' and key == 'user':
            _require(isinstance(value, dict) and 'id' in value, field, 'user with id')
            continue
        if kind == 'activity' and key in ('emoji', 'assets', 'timestamps', 'secrets', 'party'):
            spec = ('?' if spec.startswith('?') else '') + 'activity_' + key
        if kind == 'reaction' and key == 'count_details':
            spec = 'reaction_count_details'
        if kind == 'collectible' and key == 'nameplate':
            spec = 'nameplate'
        _value(spec, value, field)
        enum = _ENUMS.get(base + '.' + key)
        if enum and value is not None and key != 'integration_types_config':
            for item in value if key == 'features' else [value]:
                _require(item in enum, field, enum)
        if key in ('permissions', 'app_permissions', 'allow', 'deny', 'flags_new'):
            _require(re.fullmatch('[0-9]+', value), field, 'decimal bit set')
    if base == 'message' and 'id' in data and 'timestamp' in data:
        _require(
            snowflake(_date(data['timestamp'], path + '.timestamp')) == str((int(data['id']) >> 22) << 22),
            path + '.timestamp',
            'snowflake creation millisecond',
        )
    if base == 'guild' and 'roles' in data and 'id' in data:
        _require(any(role['id'] == data['id'] for role in data['roles']), path + '.roles', '@everyone with the guild ID')
    if kind == 'default_reaction' or kind == 'forum_tag':
        count = sum(data[k] is not None for k in ('emoji_id', 'emoji_name'))
        _require(count == 1 if kind == 'default_reaction' else count <= 1, path, 'valid emoji selection')
    if kind == 'emoji' and not partial:
        _require(data['name'] is not None, path + '.name', 'non-reaction emoji name')
    if kind in ('guild_create', 'guild_members_chunk'):
        _require(all('pending' in m for m in data['members']), path + '.members', 'pending on guild event members')
    if kind == 'message_create' and 'member' in data:
        _require('user' not in data['member'], path + '.member', 'message member without user')
    if kind == 'interaction_callback_resource':
        if 'activity_instance' in data:
            _require(data['type'] == 12, path + '.activity_instance', 'launch activity callback')
        if 'message' in data:
            _require(data['type'] in (4, 7), path + '.message', 'message callback')
    if kind == 'guild_members_chunk':
        _require(len(data['members']) <= 1000, path + '.members', 'up to 1000 members')
        _require(len(data.get('nonce', '').encode()) <= 32, path + '.nonce', 'up to 32 bytes')
        _require(0 <= data['chunk_index'] < data['chunk_count'], path + '.chunk_index', 'index within chunk count')
    if kind == 'interaction' and data['type'] != 1:
        if 'guild_id' in data:
            _require('user' not in data, path + '.user', 'member instead of DM user')
        else:
            _require('member' not in data, path + '.member', 'DM user instead of member')
        for key in ('data', 'locale', 'member' if 'guild_id' in data else 'user'):
            _require(key in data, path + '.' + key, 'interaction field')
    if kind == 'resolved_data':
        for key, member_data in data.get('members', {}).items():
            _require(key in data.get('users', {}), path + '.members', 'corresponding user')
            _require(not {'deaf', 'mute', 'user'}.intersection(member_data), path + '.members', 'partial member')
        for entry in data.get('channels', {}).values():
            allowed = 'id name type permissions app_permissions last_message_id last_pin_timestamp nsfw parent_id guild_id flags rate_limit_per_user topic position'.split()
            if entry.get('type') in (10, 11, 12):
                allowed.append('thread_metadata')
                _require('thread_metadata' in entry, path + '.channels', 'thread metadata')
            _require(entry.keys() <= set(allowed), path + '.channels', 'partial channel fields')
    if kind == 'guild_create':
        _require(all('guild_id' not in v for v in data['voice_states']), path + '.voice_states', 'states without guild_id')
    if kind == 'unavailable_guild':
        _require(data['unavailable'], path, 'unavailable guild')


def validate(kind, data, *, allow_extra=False):
    """Validate a Discord object or dispatch body. Raise ValueError with its field path.

    Set allow_extra for additional top-level keys. Known fields are checked recursively.
    """
    kind = kind.lower()
    kind = _ALIASES.get(kind, kind)
    if kind == 'guild' and isinstance(data, dict) and 'members' in data:
        kind = 'guild_create'
    if kind == 'message' and isinstance(data, dict) and ('guild_id' in data or 'member' in data):
        kind = 'message_create'
    if kind == 'guild_create' and isinstance(data, dict) and data.get('unavailable') is True:
        kind = 'unavailable_guild'
    if kind not in _FIELDS:
        raise ValueError(f'Unknown payload kind {kind!r}')
    if not allow_extra and isinstance(data, dict):
        unknown = data.keys() - {key.rstrip('?') for key in _FIELDS[kind]}
        if unknown:
            raise ValueError(f'{kind}: unknown fields {unknown}')
    _object(kind, data, kind)


def _builder(make) -> Callable[..., dict]:
    @functools.wraps(make)
    def build(id, *, allow_extra=False, **overrides) -> dict:
        _id(str(id), 'id')
        data = make(id, **overrides)
        data.update(overrides)
        name = make.__name__
        validate({'guild': 'guild_create', 'message': 'message_create'}.get(name, name), data, allow_extra=allow_extra)
        if name == 'thread':
            _require(data['type'] in (10, 11, 12), 'thread.type', 'thread channel')
        return data

    return build


EPOCH = datetime.datetime(2015, 1, 1, tzinfo=datetime.timezone.utc)


def snowflake(at):
    """Return a snowflake as a string for a datetime or Unix time in seconds."""
    if not isinstance(at, datetime.datetime):
        at = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
    result = str(((at - EPOCH) // datetime.timedelta(milliseconds=1)) << 22)
    _id(result, 'at')
    return result


def _timestamp(id):
    return (EPOCH + datetime.timedelta(milliseconds=int(id) >> 22)).isoformat()


@_builder
def user(id, **overrides):
    return dict(id=str(id), username='user', discriminator='0', global_name=None, avatar=None)


@_builder
def member(id, **overrides):
    return dict(user=user(id), roles=[], joined_at=_timestamp(id), deaf=False, mute=False, flags=0, pending=False)


@_builder
def role(id, **overrides):
    return dict(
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


@_builder
def channel(id, **overrides):
    return dict(id=str(id), type=0, name='channel', position=0, permission_overwrites=[])


@_builder
def thread(id, **overrides):
    return channel(
        id,
        type=11,
        parent_id='1',
        owner_id='1',
        message_count=0,
        member_count=1,
        thread_metadata=dict(archived=False, auto_archive_duration=1440, archive_timestamp=_timestamp(id), locked=False),
    )


@_builder
def guild(id, **overrides):
    return dict(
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


@_builder
def unavailable_guild(id, **overrides):
    return dict(id=str(id), unavailable=True)


@_builder
def message(id, **overrides):
    return dict(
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


@_builder
def voice_state(id, **overrides):
    return dict(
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


@_builder
def application(id, **overrides):
    return dict(
        id=str(id),
        name='app',
        icon=None,
        description='',
        bot_public=True,
        bot_require_code_grant=False,
        verify_key='0' * 64,
        team=None,
        flags=0,
        flags_new='0',
        owner=user(1),
    )


@_builder
def interaction(id, **overrides):
    data = dict(
        id=str(id),
        application_id='1',
        type=2,
        data=dict(id='1', name='command', type=1),
        user=user(1),
        channel=channel(1, type=1),
        channel_id='1',
        token='token',
        version=1,
        app_permissions=str((1 << 14) | (1 << 15) | (1 << 17) | (1 << 18)),
        locale='en-US',
        entitlements=[],
        authorizing_integration_owners={'1': '1'},
        context=1,
        attachment_size_limit=10485760,
    )
    if 'guild_id' in overrides:
        del data['user']
        actor = member(1, permissions='0')
        del actor['pending']
        data.update(
            context=0,
            member=actor,
            guild_locale='en-US',
            channel=channel(1),
            authorizing_integration_owners={'0': overrides['guild_id']},
        )
    if overrides.get('type') == 1:
        for field in ('data', 'user', 'locale', 'channel_id', 'channel', 'context'):
            data.pop(field, None)
    return data
