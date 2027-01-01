"""JSON-ready Discord payloads. IDs on the wire are strings."""

import datetime
from decimal import Decimal
import functools
import json
import math
from pathlib import Path
import re
from typing import Callable

SCHEMA = json.loads(Path(__file__).with_name('schema.json').read_text())
_ENUMS = SCHEMA['enums']
# Gateway events that schema.json has no table for, from Receive Events and the
# pages of the objects that some of them consist of. An 'object' is not checked further.
_EVENTS: dict = {
    'application_command_permissions_update': {
        'id': 'snowflake',
        'application_id': 'snowflake',
        'guild_id': 'snowflake',
        'permissions': 'array of object',
    },
    'auto_moderation_rule_create auto_moderation_rule_update auto_moderation_rule_delete': {
        'id': 'snowflake',
        'guild_id': 'snowflake',
        'name': 'string',
        'creator_id': 'snowflake',
        'event_type': 'integer',
        'trigger_type': 'integer',
        'trigger_metadata': 'object',
        'actions': 'array of object',
        'enabled': 'boolean',
        'exempt_roles': 'array of snowflakes',
        'exempt_channels': 'array of snowflakes',
    },
    'auto_moderation_action_execution': {
        'guild_id': 'snowflake',
        'action': 'object',
        'rule_id': 'snowflake',
        'rule_trigger_type': 'integer',
        'user_id': 'snowflake',
        'channel_id?': 'snowflake',
        'message_id?': 'snowflake',
        'alert_system_message_id?': 'snowflake',
        'content': 'string',
        'matched_keyword': '?string',
        'matched_content': '?string',
    },
    'channel_info': {'guild_id': 'snowflake', 'channels': 'array of channel info channel objects'},
    'channel_info_channel': {'id': 'snowflake', 'status?': '?string', 'voice_start_time?': '?integer'},
    'voice_channel_status_update': {'id': 'snowflake', 'guild_id': 'snowflake', 'status': '?string'},
    'voice_channel_start_time_update': {'id': 'snowflake', 'guild_id': 'snowflake', 'voice_start_time?': '?integer'},
    'thread_delete': {'id': 'snowflake', 'guild_id': 'snowflake', 'parent_id': 'snowflake', 'type': 'integer'},
    'thread_list_sync': {
        'guild_id': 'snowflake',
        'channel_ids?': 'array of snowflakes',
        'threads': 'array of channel objects',
        'members': 'array of thread member objects',
    },
    'thread_member_update': {**SCHEMA['objects']['thread_member'], 'guild_id': 'snowflake'},
    'channel_pins_update': {
        'guild_id?': 'snowflake',
        'channel_id': 'snowflake',
        'last_pin_timestamp?': '?iso8601 timestamp',
    },
    'entitlement_create entitlement_update entitlement_delete': {
        'id': 'snowflake',
        'sku_id': 'snowflake',
        'application_id': 'snowflake',
        'user_id?': 'snowflake',
        'type': 'integer',
        'deleted': 'boolean',
        'starts_at': '?iso8601 timestamp',
        'ends_at': '?iso8601 timestamp',
        'guild_id?': 'snowflake',
        'consumed?': 'boolean',
    },
    'guild_audit_log_entry_create': {
        'guild_id': 'snowflake',
        'target_id': '?string',
        'changes?': 'array of object',
        'user_id': '?snowflake',
        'id': 'snowflake',
        'action_type': 'integer',
        'options?': 'object',
        'reason?': 'string',
    },
    'guild_ban_add guild_ban_remove': {'guild_id': 'snowflake', 'user': 'a user object'},
    'guild_emojis_update': {'guild_id': 'snowflake', 'emojis': 'array of emoji objects'},
    'guild_stickers_update': {'guild_id': 'snowflake', 'stickers': 'array of sticker objects'},
    'guild_integrations_update': {'guild_id': 'snowflake'},
    'guild_role_create guild_role_update': {'guild_id': 'snowflake', 'role': 'a role object'},
    'guild_role_delete': {'guild_id': 'snowflake', 'role_id': 'snowflake'},
    'guild_scheduled_event_create guild_scheduled_event_update guild_scheduled_event_delete': {
        'id': 'snowflake',
        'guild_id': 'snowflake',
        'channel_id': '?snowflake',
        'creator_id?': '?snowflake',
        'name': 'string',
        'description?': '?string',
        'scheduled_start_time': 'iso8601 timestamp',
        'scheduled_end_time': '?iso8601 timestamp',
        'privacy_level': 'integer',
        'status': 'integer',
        'entity_type': 'integer',
        'entity_id': '?snowflake',
        'entity_metadata': '?object',
        'creator?': 'user object',
        'user_count?': 'integer',
        'image?': '?string',
        'recurrence_rule': '?object',
    },
    'guild_scheduled_event_user_add guild_scheduled_event_user_remove': {
        'guild_scheduled_event_id': 'snowflake',
        'user_id': 'snowflake',
        'guild_id': 'snowflake',
    },
    # The object's guild_id is optional. The docs don't say whether these events always have it.
    'guild_soundboard_sound_create guild_soundboard_sound_update': {
        'name': 'string',
        'sound_id': 'snowflake',
        'volume': 'float',
        'emoji_id': '?snowflake',
        'emoji_name': '?string',
        'guild_id?': 'snowflake',
        'available': 'boolean',
        'user?': 'user object',
    },
    'guild_soundboard_sound_delete': {'sound_id': 'snowflake', 'guild_id': 'snowflake'},
    'guild_soundboard_sounds_update soundboard_sounds': {
        'soundboard_sounds': 'array of soundboard sound objects',
        'guild_id': 'snowflake',
    },
    'integration_create integration_update': {
        'guild_id': 'snowflake',
        'id': 'snowflake',
        'name': 'string',
        'type': 'string',
        'enabled': 'boolean',
        'syncing?': 'boolean',
        'role_id?': 'snowflake',
        'enable_emoticons?': 'boolean',
        'expire_behavior?': 'integer',
        'expire_grace_period?': 'integer',
        'account': 'object',
        'synced_at?': 'iso8601 timestamp',
        'subscriber_count?': 'integer',
        'revoked?': 'boolean',
        'application?': 'object',
        'scopes?': 'array of strings',
    },
    'integration_delete': {'id': 'snowflake', 'guild_id': 'snowflake', 'application_id?': 'snowflake'},
    'invite_create': {
        'channel_id': 'snowflake',
        'code': 'string',
        'created_at': 'iso8601 timestamp',
        'guild_id?': 'snowflake',
        'inviter?': 'user object',
        'max_age': 'integer',
        'max_uses': 'integer',
        'target_type?': 'integer',
        'target_user?': 'user object',
        'target_application?': 'object',
        'temporary': 'boolean',
        'uses': 'integer',
        'expires_at': '?iso8601 timestamp',
        'role_ids?': 'array of snowflakes',
    },
    'invite_delete': {'channel_id': 'snowflake', 'guild_id?': 'snowflake', 'code': 'string'},
    'message_delete': {'id': 'snowflake', 'channel_id': 'snowflake', 'guild_id?': 'snowflake'},
    'message_delete_bulk': {'ids': 'array of snowflakes', 'channel_id': 'snowflake', 'guild_id?': 'snowflake'},
    'message_reaction_add': {
        'user_id': 'snowflake',
        'channel_id': 'snowflake',
        'message_id': 'snowflake',
        'guild_id?': 'snowflake',
        'member?': 'guild member object',
        'emoji': 'partial emoji object',
        'message_author_id?': 'snowflake',
        'burst': 'boolean',
        'burst_colors?': 'array of strings',
        'type': 'integer',
    },
    'message_reaction_remove': {
        'user_id': 'snowflake',
        'channel_id': 'snowflake',
        'message_id': 'snowflake',
        'guild_id?': 'snowflake',
        'emoji': 'partial emoji object',
        'burst': 'boolean',
        'type': 'integer',
    },
    'message_reaction_remove_all': {'channel_id': 'snowflake', 'message_id': 'snowflake', 'guild_id?': 'snowflake'},
    'message_reaction_remove_emoji': {
        'channel_id': 'snowflake',
        'guild_id?': 'snowflake',
        'message_id': 'snowflake',
        'emoji': 'partial emoji object',
    },
    'typing_start': {
        'channel_id': 'snowflake',
        'guild_id?': 'snowflake',
        'user_id': 'snowflake',
        'timestamp': 'integer',
        'member?': 'guild member object',
    },
    'voice_channel_effect_send': {
        'channel_id': 'snowflake',
        'guild_id': 'snowflake',
        'user_id': 'snowflake',
        'emoji?': '?emoji object',
        'animation_type?': '?integer',
        'animation_id?': 'integer',
        'sound_id?': 'integer or string',
        'sound_volume?': 'float',
    },
    'webhooks_update': {'guild_id': 'snowflake', 'channel_id': 'snowflake'},
    'stage_instance_create stage_instance_update stage_instance_delete': {
        'id': 'snowflake',
        'guild_id': 'snowflake',
        'channel_id': 'snowflake',
        'topic': 'string',
        'privacy_level': 'integer',
        'discoverable_disabled': 'boolean',
        'guild_scheduled_event_id': '?snowflake',
    },
    'subscription_create subscription_update subscription_delete': {
        'id': 'snowflake',
        'user_id': 'snowflake',
        'sku_ids': 'array of snowflakes',
        'entitlement_ids': 'array of snowflakes',
        'renewal_sku_ids': '?array of snowflakes',
        'current_period_start': 'iso8601 timestamp',
        'current_period_end': 'iso8601 timestamp',
        'status': 'integer',
        'canceled_at': '?iso8601 timestamp',
        'country?': 'string',
    },
}
_FIELDS = {**SCHEMA['objects'], **{kind: fields for kinds, fields in _EVENTS.items() for kind in kinds.split()}}
# The generated tables reflect the prose docs. These optional fields also
# appeared in the observed HTTP projections and are accepted in fixture data.
_FIELDS['application'] = {
    **_FIELDS['application'],
    'type?': '?integer',
    'eligible_oauth2_scopes?': 'array of strings',
    'explicit_content_filter?': 'integer',
}
for _name in ('guild', 'guild_create'):
    _FIELDS[_name] = {
        **_FIELDS[_name],
        'home_header?': '?string',
        'widget_enabled?': 'boolean',
        'widget_channel_id?': '?snowflake',
    }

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


def _number(value):
    return int(value.lstrip('0') or '0')


def _id(value, path):
    _require(
        isinstance(value, str)
        and re.fullmatch(r'[0-9]+', value)
        and len(value.lstrip('0')) <= len(str(2**64 - 1))
        and _number(value) < 2**64,
        path,
        'uint64 snowflake string',
    )


def _date(value, path):
    # Normalize fractions before fromisoformat, whose grammar differs across Python versions.
    match = isinstance(value, str) and re.fullmatch(
        r'([0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])'
        r'(?:\.([0-9]+))?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?',
        value,
    )
    if not match:
        raise ValueError(f'{path}: expected ISO8601 timestamp')
    stamp, fraction, offset = match.groups('')
    try:
        result = datetime.datetime.fromisoformat(stamp + '.' + fraction[:6].ljust(6, '0') + offset.replace('Z', '+00:00'))
    except ValueError:
        raise ValueError(f'{path}: expected ISO8601 timestamp') from None
    _require(result.tzinfo is not None, path, 'timestamp with UTC offset')
    return result


# Minimum fields of partial objects, by enclosing table and field. An empty
# tuple means the docs specify no minimum. Prohibited fields are checked below.
_PARTIAL = {
    'application.bot': (),
    'application.owner': (),
    'application.guild': (),
    'guild_create.presences': (),
    'guild_create.voice_states': (),
    'interaction.channel': (),
    'interaction.guild': (),
    'message.application': (),
    'message_create.application': (),
    'message_create.member': (),
    'message_interaction.member': (),
    'message_snapshot.message': (),
    'message_reaction_add.emoji': ('id', 'name'),
    'message_reaction_remove.emoji': ('id', 'name'),
    'message_reaction_remove_emoji.emoji': ('id', 'name'),
    'reaction.emoji': ('id', 'name'),
    'resolved_data.channels': ('id', 'type'),
    # The User Command Interaction example omits flags on the resolved member.
    'resolved_data.members': ('roles', 'joined_at'),
    'resolved_data.messages': (),
    'webhook.source_channel': (),
    'webhook.source_guild': (),
}


def _value(spec, value, path, partial=None):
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
            'buttons': 'string',  # Gateway receives labels, sends objects.
            'message components': 'message_component',
        }.get(item, item)
        for i, element in enumerate(value):
            _value(item, element, f'{path}[{i}]', partial)
    elif spec.startswith('map of snowflakes to '):
        _require(isinstance(value, dict), path, spec)
        for key, entry in value.items():
            _id(key, path)
            _value(spec.split(' to ')[1], entry, f'{path}.{key}', partial)
            if 'id' in entry:
                _id(entry['id'], f'{path}.{key}.id')
                _require(_number(entry['id']) == _number(key), path, 'key equal to object ID')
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
            if ' or ' in spec:
                _require(value['type'] in (2, 3), path + '.type', 'command or component')
            kind = {2: 'application_command', 3: 'message_component', 5: 'modal_submit'}.get(
                value.get('type'), 'unknown'
            ) + '_interaction_metadata'
            _require(kind in _FIELDS, path, spec)
        if spec.startswith('partial '):
            assert partial is not None, spec
            _require(set(partial) <= value.keys(), path, partial)
        _object(kind, value, path, partial=partial is not None)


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
        _value(spec, value, field, _PARTIAL.get(kind + '.' + key))
        enum = _ENUMS.get(kind + '.' + key) or _ENUMS.get(base + '.' + key)
        if enum and value is not None and key != 'integration_types_config':
            for item in value if key == 'features' else [value]:
                _require(item in enum, field, enum)
        if isinstance(value, list):
            continue  # An application command's permissions are a list.
        if key in ('permissions', 'app_permissions', 'allow', 'deny', 'flags_new'):
            _require(re.fullmatch('[0-9]+', value), field, 'decimal bit set')
    _rules(kind, base, data, path, partial)


def _attribution(data, path, partial):
    kind = data.get('type')
    reference = data.get('message_reference', {})
    forward = reference.get('type') == 1
    snapshots = data.get('message_snapshots', [])
    if not partial or 'message_reference' in data and 'message_snapshots' in data:
        _require(bool(snapshots) == forward, path, 'snapshot paired with forward reference')
    _require(len(snapshots) <= 1, path, 'at most one snapshot')

    if 'referenced_message' in data:
        if kind is not None:
            _require(kind in (19, 21, 23), path + '.referenced_message', 'reply, thread starter or context menu')
        _require(not forward, path, 'default reference for referenced_message')
    if kind == 21:
        _require(not any(data.get(k) for k in ('content', 'embeds', 'attachments')), path, 'empty thread starter')

    # A snapshot or resolved partial message need not include the reference.
    if partial and not reference:
        return
    field = path + '.message_reference'
    if kind in (12, 18, 21) or data.get('flags', 0) & 2:
        _require('guild_id' in reference, field, 'originating guild')
    if kind in (19, 21, 46) or 'referenced_message' in data or data.get('flags', 0) & 2:
        _require('message_id' in reference, field, 'originating message')
    if kind in (19, 21, 46) or (kind == 23 and reference):
        _require(not forward, field, 'default reference')
        if kind == 23:
            _require('message_id' in reference, field, 'target message')
        if 'channel_id' in data:
            same = _number(reference['channel_id']) == _number(data['channel_id'])
            _require(same == (kind != 21), field, 'parent channel for starters, same channel otherwise')
        if 'guild_id' in data:
            _require(
                'guild_id' in reference and _number(reference['guild_id']) == _number(data['guild_id']),
                field,
                'matching guild',
            )
    target = data.get('referenced_message')
    if target is not None:
        _require(
            _number(reference['message_id']) == _number(target['id'])
            and _number(reference['channel_id']) == _number(target['channel_id']),
            field,
            'matching target',
        )


def _rules(kind, base, data, path, partial):
    """Cross-field constraints on incoming objects, after checking their wire types."""
    if base == 'message' and 'id' in data and 'timestamp' in data:
        _require(
            snowflake(_date(data['timestamp'], path + '.timestamp')) == str((_number(data['id']) >> 22) << 22),
            path + '.timestamp',
            'snowflake creation millisecond',
        )
    if base == 'guild' and 'roles' in data and 'id' in data:
        _require(
            any(_number(role['id']) == _number(data['id']) for role in data['roles']),
            path + '.roles',
            '@everyone with the guild ID',
        )
    if base == 'guild' and 'features' in data and 'ENHANCED_ROLE_COLORS' not in data['features']:
        for role_data in data.get('roles', []):
            colors = role_data['colors']
            _require(colors['secondary_color'] is None and colors['tertiary_color'] is None, path, 'basic role colors')
    if kind == 'role':
        _require(data['color'] == data['colors']['primary_color'], path + '.color', 'primary role color')
    if kind in ('application', 'ready_application') and 'flags' in data:
        _require(0 <= data['flags'] < 2**31, path + '.flags', '31-bit application flags')
        if 'flags_new' in data:
            _require(data['flags'] == _low_flags(data['flags_new']), path + '.flags', 'low bits of flags_new')
    if kind == 'activity':
        _require(len(data.get('buttons', [])) <= 2, path + '.buttons', 'at most two labels')
    if kind == 'presence_update' and data.get('status') == 'offline':
        _require(not data.get('client_status'), path + '.client_status', 'no active platforms while offline')
    if kind == 'message_reference':
        _require('channel_id' in data, path, 'channel_id on received references')
        if data.get('type') == 1:
            _require('message_id' in data, path, 'forwarded message ID')
    if base == 'message':
        if 'thread' in data:
            _thread(data['thread'], path + '.thread')
        _attribution(data, path, partial)
    if kind == 'message_snapshot':
        allowed = 'type content embeds attachments timestamp edited_timestamp flags mentions mention_roles stickers sticker_items components'
        _require(data['message'].keys() <= set(allowed.split()), path, 'snapshot fields')
        if 'type' in data['message']:
            _require(data['message']['type'] in (0, 19, 20, 23), path, 'forwardable message type')
    if kind == 'message_create':
        if 'member' in data:
            _require('user' not in data['member'], path + '.member', 'message member without user')
        if data.get('flags', 0) & 64:
            _require(not {'guild_id', 'member'}.intersection(data), path, 'ephemeral message without guild_id or member')
        if 'webhook_id' in data:
            _require('member' not in data, path, 'webhook message without member')
        for i, mention in enumerate(data['mentions']):
            if 'member' in mention:
                _object('guild_member', mention['member'], f'{path}.mentions[{i}].member', partial=True)
                _require('user' not in mention['member'], path, 'mention member without user')
    if kind == 'default_reaction' or kind == 'forum_tag':
        count = sum(data[k] is not None for k in ('emoji_id', 'emoji_name'))
        _require(count == 1 if kind == 'default_reaction' else count <= 1, path, 'valid emoji selection')
    if kind == 'emoji' and not partial:
        _require(data['name'] is not None, path + '.name', 'non-reaction emoji name')
    if kind in ('guild_create', 'guild_members_chunk'):
        _require(all('pending' in m for m in data['members']), path + '.members', 'pending on guild event members')
    if kind == 'interaction_callback_resource':
        if 'activity_instance' in data:
            _require(data['type'] == 12, path + '.activity_instance', 'launch activity callback')
        if 'message' in data:
            _require(data['type'] in (4, 7), path + '.message', 'message callback')
    if kind == 'guild_members_chunk':
        _require(len(data['members']) <= 1000, path + '.members', 'up to 1000 members')
        _require(len(data.get('nonce', '').encode()) <= 32, path + '.nonce', 'up to 32 bytes')
        _require(0 <= data['chunk_index'] < data['chunk_count'], path + '.chunk_index', 'index within chunk count')
    if kind == 'message_component_data' and data['component_type'] in (3, 5, 6, 7, 8):
        _require('values' in data, path + '.values', 'select values')
        if data['component_type'] != 3:
            for entry in data['values']:
                _id(entry, path + '.values')
    if kind == 'application_command_interaction_data_option':
        _require(('value' in data) != ('options' in data), path, 'one of value or options')
        _require(('options' in data) == (data['type'] in (1, 2)), path, 'options only on subcommands and groups')
    if kind == 'interaction' and data['type'] == 1:
        _require(not {'data', 'locale'}.intersection(data), path, 'ping without data or locale')
    if kind == 'interaction' and data['type'] != 1:
        if 'context' in data:
            _require((data['context'] == 0) == ('guild_id' in data), path + '.context', 'matching interaction context')
        owners = data['authorizing_integration_owners']
        if '0' in owners:
            _require(
                _number(owners['0']) == _number(data.get('guild_id', '0')),
                path,
                'guild installation owner or bot DM sentinel',
            )
            _require(data.get('context') != 2, path, 'guild installation in guild or bot DM')
        if 'guild_id' in data:
            _require('user' not in data, path + '.user', 'member instead of DM user')
        else:
            _require('member' not in data, path + '.member', 'DM user instead of member')
        for key in ('data', 'locale', 'member' if 'guild_id' in data else 'user'):
            _require(key in data, path + '.' + key, 'interaction field')
        if 'guild_id' in data:
            _require('user' in data['member'], path + '.member.user', 'invoking user')
    if kind == 'resolved_data':
        users = {_number(key) for key in data.get('users', {})}
        for key, member_data in data.get('members', {}).items():
            _require(_number(key) in users, path + '.members', 'corresponding user')
            _require(not {'deaf', 'mute', 'user'}.intersection(member_data), path + '.members', 'partial member')
        for entry in data.get('channels', {}).values():
            allowed = 'id name type permissions app_permissions last_message_id last_pin_timestamp nsfw parent_id guild_id flags rate_limit_per_user topic position'.split()
            if entry.get('type') in (10, 11, 12):
                allowed.append('thread_metadata')
                _require('thread_metadata' in entry, path + '.channels', 'thread metadata')
            _require(entry.keys() <= set(allowed), path + '.channels', 'partial channel fields')
    if kind == 'guild_create':
        for entry in data['threads']:
            _thread(entry, path + '.threads')
            _require(not entry.get('thread_metadata', {}).get('archived'), path + '.threads', 'active threads')
        _require(all('guild_id' not in v for v in data['voice_states']), path + '.voice_states', 'states without guild_id')
    if kind == 'unavailable_guild':
        _require(data['unavailable'], path, 'unavailable guild')


def _low_flags(value):
    # Allow arbitrarily long decimal strings without relying on int's digit cap.
    result = 0
    for digit in value:
        result = (result * 10 + int(digit)) % 2**31
    return result


def _thread(data, path):
    _require(data['type'] in (10, 11, 12), path + '.type', 'thread channel')


def validate(kind, data, *, allow_extra=False):
    """Validate a Discord object or dispatch body. Raise ValueError with its field path.

    Set allow_extra for additional top-level keys. Known fields are checked recursively.
    """
    kind = kind.lower()
    is_thread = kind == 'thread'
    kind = _ALIASES.get(kind, kind)
    if kind == 'guild' and isinstance(data, dict) and 'members' in data:
        kind = 'guild_create'
    if kind == 'message':
        kind = 'message_create'
    if kind == 'guild_create' and isinstance(data, dict) and data.get('unavailable') is True:
        kind = 'unavailable_guild'
    if kind not in _FIELDS:
        raise ValueError(f'Unknown payload kind {kind!r}')
    if not allow_extra and isinstance(data, dict):
        unknown = data.keys() - {key.rstrip('?') for key in _FIELDS[kind]}
        if unknown:
            raise ValueError(f'{kind}: unknown fields {unknown}')
    try:
        json.dumps(data, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{kind}: expected JSON data') from exc
    _object(kind, data, kind)
    if is_thread:
        _thread(data, 'thread')


def _builder(make) -> Callable[..., dict]:
    @functools.wraps(make)
    def build(id, *, allow_extra=False, **overrides) -> dict:
        _id(str(id), 'id')
        data = make(id, **overrides)
        data.update(overrides)
        name = make.__name__
        validate({'guild': 'guild_create', 'message': 'message_create'}.get(name, name), data, allow_extra=allow_extra)
        return data

    return build


EPOCH = datetime.datetime(2015, 1, 1, tzinfo=datetime.timezone.utc)


def snowflake(at):
    """Return a snowflake as a string for a datetime or Unix time in seconds."""
    if isinstance(at, datetime.datetime):
        _require(at.utcoffset() is not None, 'at', 'aware datetime')
        millis = (at - EPOCH) // datetime.timedelta(milliseconds=1)
    else:
        _require(type(at) in (int, float) and 1420070400 <= at < 1420070400 + 2**42 / 1000, 'at', 'snowflake time')
        # Preserve the decimal spelling of float seconds. Integer arithmetic
        # avoids the caller's decimal precision, rounding mode and traps.
        numerator, denominator = Decimal(str(at)).as_integer_ratio()
        millis = numerator * 1000 // denominator - 1420070400000
    result = str(millis << 22)
    _id(result, 'at')
    return result


def _timestamp(id):
    return (EPOCH + datetime.timedelta(milliseconds=_number(str(id)) >> 22)).isoformat()


@_builder
def user(id, **overrides):
    return dict(id=str(id), username='user', discriminator='0', global_name=None, avatar=None)


def rest_user(user_payload):
    return {'flags': 0, 'public_flags': 0, 'primary_guild': None, **user_payload}


def current_user(user_payload):
    return dict(rest_user(user_payload), locale='en-US', mfa_enabled=False, premium_type=0)


@_builder
def member(id, **overrides):
    return dict(
        user=user(id),
        roles=[],
        joined_at=_timestamp(id),
        deaf=False,
        mute=False,
        flags=0,
        pending=False,
        avatar=None,
        banner=None,
        nick=None,
        premium_since=None,
        communication_disabled_until=None,
    )


@_builder
def role(id, **overrides):
    colors = overrides.get('colors')
    color = colors.get('primary_color', 0) if isinstance(colors, dict) else overrides.get('color', 0)
    return dict(
        id=str(id),
        name='@everyone',
        color=color,
        colors=dict(primary_color=color, secondary_color=None, tertiary_color=None),
        hoist=False,
        position=0,
        permissions='0',
        managed=False,
        mentionable=False,
        flags=0,
        icon=None,
        unicode_emoji=None,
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
        home_header=None,
        widget_enabled=False,
        widget_channel_id=None,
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
    bits = overrides.get('flags_new', str(overrides.get('flags', 0)))
    return dict(
        id=str(id),
        name='app',
        icon=None,
        description='',
        bot_public=True,
        bot_require_code_grant=False,
        verify_key='0' * 64,
        team=None,
        flags=_low_flags(bits) if isinstance(bits, str) and re.fullmatch('[0-9]+', bits) else 0,
        flags_new=bits,
        owner=user(1),
    )


def current_application(bot, *, flags=0):
    return application(
        bot['id'],
        bot=rest_user(bot),
        owner=rest_user(user(1)),
        type=None,
        flags=flags,
        approximate_guild_count=0,
        approximate_user_authorization_count=0,
        approximate_user_install_count=0,
        eligible_oauth2_scopes=[],
        explicit_content_filter=0,
        interactions_endpoint_url=None,
        redirect_uris=[],
        role_connections_verification_url=None,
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
