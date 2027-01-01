import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fakes import payloads
from fakes.http import Limits, Rest
from fakes.interactions import Interactions


CHANNEL = '/channels/2/messages'
WEBHOOK = '/webhooks/1/hook'
COMMANDS = '/applications/1/commands'
NOW = 1700000000


@pytest.fixture(params=[Rest, Interactions])
def api(request):
    instance = Rest(limits=Limits()) if request.param is Rest else Interactions()

    def exchange(method, path, body=None, **query):
        kwargs = {'headers': {'Authorization': 'Bot bot'}} if isinstance(instance, Rest) else {}
        status, _, payload = instance.handle(method, path, query, body, lambda: NOW, **kwargs)
        return status, payload

    return instance, exchange


def test_nonce_replay_is_bound_to_the_original_channel(api):
    fixture, send = api
    data = dict(content='audit', nonce=-31, enforce_nonce=True)
    status, original = send('POST', CHANNEL, data)
    assert status == 200 and original['nonce'] == -31
    status, error = send('POST', '/channels/3/messages', data)
    assert (status, error['code']) == (404, 10008)
    assert send('POST', CHANNEL, dict(data, nonce='-31')) == (200, original)
    assert list(fixture.messages) == [original['id']]
    assert len(fixture.store.events) == 1


def test_nonce_validates_replay_and_keeps_deleted_binding(api):
    fixture, send = api
    data = dict(content='audit', nonce='reserved', enforce_nonce=True)
    status, original = send('POST', CHANNEL, data)
    assert status == 200
    ids_before = fixture.store.ids.used.copy()
    invalid = dict(data, embeds=[{'description': 'audit', 'color': -1}])
    other = '/channels/3/messages'
    for channel in (CHANNEL, other):
        status, error = send('POST', channel, invalid)
        assert (status, error['code']) == (400, 50035)
    assert send('POST', CHANNEL, data) == (200, original)
    assert fixture.store.ids.used == ids_before
    assert [name for name, _ in fixture.store.events] == ['MESSAGE_CREATE']

    assert send('DELETE', f'{CHANNEL}/{original["id"]}') == (204, None)
    for channel in (CHANNEL, other):
        status, error = send('POST', channel, invalid)
        assert (status, error['code']) == (400, 50035)
        status, error = send('POST', channel, data)
        assert (status, error['code']) == (404, 10008)
    assert fixture.store.ids.used == ids_before
    assert not fixture.messages
    assert [name for name, _ in fixture.store.events] == ['MESSAGE_CREATE', 'MESSAGE_DELETE']


def test_unenforced_send_rebinds_nonce(api):
    _, send = api
    data = dict(content='first', nonce='rebound')
    status, first = send('POST', CHANNEL, data)
    assert status == 200
    status, second = send('POST', CHANNEL, dict(data, content='second'))
    assert status == 200 and second['id'] != first['id']
    assert send('POST', CHANNEL, dict(data, enforce_nonce=True)) == (200, second)


def test_nonce_graph_replays_every_transition():
    graph = Path(__file__).resolve().parents[1] / 'specs/fakes-http/nonce-graph.json'
    reuse_seconds = 300  # Fixture policy. Discord's lifetime after deletion is unmeasured.
    for (channel, binding), edges in json.loads(graph.read_bytes()):
        for op, expected in enumerate(edges, 1):
            rest = Rest(limits=Limits())
            now = NOW
            channels_by_id = {}

            def handle(method, path, body=None):
                return rest.handle(method, path, {}, body, lambda: now, headers={'Authorization': 'Bot bot'})

            def post(target, enforce, valid=True):
                data = dict(content='audit', nonce='n', enforce_nonce=enforce)
                if not valid:
                    data['embeds'] = [{'description': 'audit', 'color': -1}]
                result = handle('POST', f'/channels/{target}/messages', data)
                if result[0] == 200:
                    channels_by_id[result[2]['id']] = target
                return result

            def delete():
                (target,) = rest.messages.values()
                path = f'/channels/{target["channel_id"]}/messages/{target["id"]}'
                assert handle('DELETE', path)[0] == 204

            if binding:
                assert post(channel, False)[0] == 200
                if binding == 2:
                    delete()
            before = set(rest.messages)
            if op == 5:
                old_id = rest.store.nonces[('1', 'n')][1] if binding else None
                now += reuse_seconds
                if binding == 1:
                    status, _, body = post(channel, True)
                    assert status == 200 and body['id'] == old_id
                elif binding == 2:
                    status, _, body = post(channel, True)
                    assert (status, body['code']) == (404, 10008)
                assert rest.messages.keys() == before

                # Time alone has no reply. A send just after expiry must behave as if
                # the binding were empty, even when the deleted message is gone.
                assert expected == [0, 0, 0]
                now += 1
                status, _, body = post(1, True)
                assert status == 200 and body['id'] != old_id
                assert rest.messages.keys() == before | {body['id']}
                assert rest.store.nonces[('1', 'n')] == (now, body['id'])
                continue
            if op <= 4:
                status, _, body = post((op - 1) % 2 + 1, op <= 2)
                if status == 404:
                    assert body['code'] == 10008 and rest.messages.keys() == before
                    reply = 3
                else:
                    assert status == 200
                    reply = 2 if body['id'] in before else 1
            elif op == 7:
                status, _, body = post(1, True, valid=False)
                assert (status, body['code']) == (400, 50035)
                assert rest.messages.keys() == before
                reply = 4
            else:
                if rest.messages:
                    delete()
                reply = 0
            record = rest.store.nonces.get(('1', 'n'))
            if record is None:
                next_channel, next_binding = 0, 0
            else:
                ident = record[1]
                next_channel = channels_by_id[ident]
                next_binding = 1 if ident in rest.messages else 2
            assert [reply, next_channel, next_binding] == expected


@pytest.mark.parametrize(
    ('data', 'code'),
    [
        ({'sticker_ids': ['0']}, 50081),
        ({'embeds': [{'title': 'x', 'color': -1}]}, 50035),
        ({'embeds': [{'title': 'x', 'color': 0x1000000}]}, 50035),
        ({'allowed_mentions': {'parse': ['users', 'users']}}, 50035),
        ({'allowed_mentions': {'users': ['2', '2']}}, 50035),
        ({'allowed_mentions': {'roles': ['2', '2']}}, 50035),
        ({'nonce': 2**63}, 50035),
        ({'nonce': -(2**63) - 1}, 50035),
    ],
)
def test_rejected_message_values_leave_the_store_empty(api, data, code):
    fixture, send = api
    status, error = send('POST', CHANNEL, dict(content='audit', **data))
    assert (status, error['code']) == (400, code)
    assert not fixture.messages and not fixture.store.events


def test_message_accepts_upper_color_and_lower_nonce_bounds(api):
    _, send = api
    status, message = send('POST', CHANNEL, {'nonce': -(2**63), 'embeds': [{'title': 'x', 'color': 0xFFFFFF}]})
    assert status == 200 and message['nonce'] == -(2**63) and message['embeds'][0]['color'] == 0xFFFFFF


def test_message_nulls_and_default_fields(api):
    _, send = api
    poll = dict(question={'text': 'q'}, answers=[{'poll_media': {'text': 'a'}}], duration=None)
    status, message = send('POST', CHANNEL, dict(poll=poll, flags=None, tts=None))
    assert status == 200
    assert message['flags'] == 0 and message['tts'] is False
    assert message['poll']['expiry'].startswith('2023-11-15')
    assert {k: message['author'][k] for k in ('flags', 'public_flags', 'primary_guild')} == {
        'flags': 0,
        'public_flags': 0,
        'primary_guild': None,
    }
    reply = dict(
        content='r', message_reference={'message_id': message['id']}, embeds=[{'fields': [{'name': 'a', 'value': 'b'}]}]
    )
    status, response = send('POST', CHANNEL, reply)
    assert status == 200 and response['message_reference']['type'] == 0
    assert response['embeds'][0]['fields'][0]['inline'] is False
    status, response = send('POST', CHANNEL, dict(flags=32768, components=[dict(type=10, content='x')]))
    assert status == 200 and response['components'][0]['id'] == 1


@pytest.mark.parametrize(
    ('duration', 'hours'),
    [
        (1.0, 1),
        (1.4, 1),
        (1.5, 1),
        (1.9, 1),
        (0.5, None),
        (768.9, 768),
        (769, None),
        (None, 24),
        ('omitted', 24),
    ],
)
def test_poll_expiry_uses_whole_hours(api, duration, hours):
    fixture, send = api
    poll = dict(question={'text': 'question'}, answers=[{'poll_media': {'text': 'answer'}}])
    if duration != 'omitted':
        poll['duration'] = duration

    status, payload = send('POST', CHANNEL, {'poll': poll})
    if hours is None:
        assert (status, payload['code']) == (400, 50035)
        assert not fixture.messages and not fixture.store.events
    else:
        assert status == 200
        expiry = datetime.fromtimestamp(NOW, timezone.utc) + timedelta(hours=hours)
        assert datetime.fromisoformat(payload['poll']['expiry']) == expiry


def test_login_projections(api):
    _, send = api
    status, user = send('GET', '/users/@me')
    assert status == 200 and user['locale'] == 'en-US' and user['mfa_enabled'] is False
    assert user['flags'] == user['public_flags'] == 0 and user['primary_guild'] is None
    for route in ('/applications/@me', '/oauth2/applications/@me'):
        status, app = send('GET', route)
        assert status == 200 and app['type'] is None and app['redirect_uris'] == []
        assert app['approximate_guild_count'] == 0 and app['eligible_oauth2_scopes'] == []
        assert app['approximate_user_authorization_count'] == app['approximate_user_install_count'] == 0
        assert app['role_connections_verification_url'] is None and app['interactions_endpoint_url'] is None
        assert app['explicit_content_filter'] == 0 and 'locale' not in app['bot']


def test_guild_resource_defaults():
    member = payloads.member(1)
    assert all(member[k] is None for k in ('avatar', 'banner', 'nick', 'premium_since', 'communication_disabled_until'))
    role = payloads.role(1)
    assert role['icon'] is None and role['unicode_emoji'] is None
    guild = payloads.guild(1)
    assert guild['home_header'] is None and guild['widget_enabled'] is False and guild['widget_channel_id'] is None


def test_webhook_field_bounds_and_avatar_shape():
    rest = Rest(limits=Limits())
    rest.webhook(avatar='configured')
    assert rest.handle('PATCH', WEBHOOK, {}, {'name': 'a' * 80}, lambda: NOW)[0] == 200
    for name in ('', 'a' * 81):
        assert rest.handle('PATCH', WEBHOOK, {}, {'name': name}, lambda: NOW)[0] == 400
    for extra in ({'username': 'a' * 81}, {'avatar_url': 'not-a-url'}):
        status, _, error = rest.handle('POST', WEBHOOK, {'wait': 'true'}, dict(content='x', **extra), lambda: NOW)
        assert (status, error['code']) == (400, 50035)
    variants = [
        ({}, 'configured'),
        ({'avatar_url': ''}, 'configured'),
        ({'avatar_url': 'https://example.invalid/avatar.png'}, None),
        ({'avatar_url': 'http://example.invalid/avatar.png'}, None),
    ]
    for fields, avatar in variants:
        data = dict(content='x', flags=None, tts=None, **fields)
        status, _, body = rest.handle('POST', WEBHOOK, {'wait': 'true'}, data, lambda: NOW)
        assert status == 200 and body['author']['avatar'] == avatar
        assert body['flags'] == 0 and body['tts'] is False
        assert body['author']['flags'] == body['author']['public_flags'] == 0 and body['author']['primary_guild'] is None


def test_webhook_avatar_override_requires_http():
    rest = Rest(limits=Limits())
    rest.webhook()
    data = dict(content='x', avatar_url='ftp://example.invalid/avatar.png')
    status, _, error = rest.handle('POST', WEBHOOK, {'wait': 'true'}, data, lambda: NOW)
    assert (status, error['code']) == (400, 50035)


def test_interaction_message_creates_accept_null_flags_and_tts():
    api = Interactions()
    event = api.deliver(lambda: NOW)
    token = event['token']
    callback = f'/interactions/{event["id"]}/{token}/callback'
    followup = f'/webhooks/{event["application_id"]}/{token}'
    data = dict(content='audit', flags=None, tts=None)

    status, _, response = api.handle('POST', callback, {'with_response': 'true'}, dict(type=4, data=data), lambda: NOW)
    assert status == 200
    original = response['resource']['message']
    assert original['flags'] == 0 and original['tts'] is False

    status, _, message = api.handle('POST', followup, {}, data, lambda: NOW)
    assert status == 200 and message['flags'] == 0 and message['tts'] is False


@pytest.mark.parametrize('field', ['contexts', 'integration_types'])
@pytest.mark.parametrize('operation', ['POST', 'PUT', 'PATCH'])
def test_duplicate_command_contexts_are_rejected_atomically(field, operation):
    fixture = Interactions()
    good = dict(name='audit', description='old')
    status, _, entry = fixture.handle('POST', COMMANDS, {}, good, lambda: NOW)
    assert status == 201
    data = dict(good, description='new', **{field: [0, 0]})
    path = COMMANDS + '/' + entry['id'] if operation == 'PATCH' else COMMANDS
    status, _, error = fixture.handle(operation, path, {}, [data] if operation == 'PUT' else data, lambda: NOW)
    assert (status, error['code']) == (400, 50035)
    assert list(fixture.commands[None].values()) == [entry]
