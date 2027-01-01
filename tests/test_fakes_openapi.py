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
    data = dict(content='audit', nonce='one', enforce_nonce=True)
    status, original = send('POST', CHANNEL, data)
    assert status == 200
    assert send('POST', CHANNEL, data) == (200, original)
    status, error = send('POST', '/channels/3/messages', data)
    assert (status, error['code']) == (404, 10008)
    assert list(fixture.messages) == [original['id']]
    assert len(fixture.store.events) == 1


def test_nonce_graph_replays_every_transition():
    graph = Path(__file__).resolve().parents[1] / 'specs/fakes-http/nonce-graph.json'
    for (channel, seen), edges in json.loads(graph.read_bytes()):
        for expired_by_delete in (False, True):
            for op, expected in enumerate(edges, 1):
                rest = Rest(limits=Limits())
                now = NOW

                def handle(method, path, body=None):
                    return rest.handle(method, path, {}, body, lambda: now, headers={'Authorization': 'Bot bot'})

                def post(target, enforce):
                    return handle(
                        'POST',
                        f'/channels/{target}/messages',
                        {
                            'content': 'audit',
                            'nonce': 'n',
                            'enforce_nonce': enforce,
                        },
                    )

                def forget():
                    (target,) = rest.messages.values()
                    handle('DELETE', f'/channels/{target["channel_id"]}/messages/{target["id"]}')

                if channel:
                    assert post(channel, False)[0] == 200
                    if not seen:
                        if expired_by_delete:
                            forget()
                        else:
                            now += 301
                before = set(rest.messages)
                if op <= 4:
                    status, _, body = post((op - 1) % 2 + 1, op <= 2)
                    if status == 404:
                        assert body['code'] == 10008 and rest.messages.keys() == before
                        reply = 3
                    else:
                        assert status == 200
                        reply = 2 if body['id'] in before else 1
                else:
                    if op == 5:
                        now += 301
                    elif rest.messages:
                        forget()
                    reply = 0
                binding = rest.store.nonces.get(('1', 'n'))
                if binding is None:
                    next_channel, next_seen = 0, False
                else:
                    sent_at, ident = binding
                    next_channel = int(rest.messages[ident]['channel_id']) if ident in rest.messages else channel
                    next_seen = now - sent_at <= 300 and ident in rest.messages
                assert [reply, next_channel, next_seen] == expected


@pytest.mark.parametrize(
    ('data', 'code'),
    [
        ({'sticker_ids': ['0']}, 50081),
        ({'embeds': [{'title': 'x', 'color': -1}]}, 50035),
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
    rest.webhook()
    assert rest.handle('PATCH', WEBHOOK, {}, {'name': 'a' * 80}, lambda: NOW)[0] == 200
    for name in ('', 'a' * 81):
        assert rest.handle('PATCH', WEBHOOK, {}, {'name': name}, lambda: NOW)[0] == 400
    for extra in ({'username': 'a' * 81}, {'avatar_url': 'not-a-url'}):
        status, _, error = rest.handle('POST', WEBHOOK, {'wait': 'true'}, dict(content='x', **extra), lambda: NOW)
        assert (status, error['code']) == (400, 50035)
    for url in ('', 'https://example.invalid/avatar.png'):
        status, _, body = rest.handle('POST', WEBHOOK, {'wait': 'true'}, {'content': 'x', 'avatar_url': url}, lambda: NOW)
        assert status == 200 and body['author']['avatar'] is None
        assert body['author']['flags'] == body['author']['public_flags'] == 0 and body['author']['primary_guild'] is None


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
