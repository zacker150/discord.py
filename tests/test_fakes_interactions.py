"""Wire schemas, complete TLC replay, and examples beyond the finite alphabet."""

from copy import copy
from typing import Any
from pathlib import Path

import pytest

from fakes.interactions import Interactions, Invalid

CHANNEL = '/channels/1/messages'
COMMANDS = '/applications/1/commands'
GUILD = '/applications/1/guilds/2/commands'
BUTTON = dict(type=2, style=1, label='ok', custom_id='ok')
ROW = dict(type=1, components=[BUTTON])
LABEL: dict = dict(type=18, label='Name', component=dict(type=4, style=1, custom_id='name'))
MODAL = dict(title='Title', custom_id='form', components=[LABEL])
COMMAND = dict(name='go', description='go')


def fields(payload, **schema):
    for key, expected in schema.items():
        value = payload[key]
        assert type(value) in (expected if isinstance(expected, tuple) else (expected,)), (key, value)
        if key in ('id', 'application_id', 'channel_id', 'version') and expected is str:
            assert value.isdecimal() and 0 < int(value) < 2**64


def user(payload):
    fields(payload, id=str, username=str, discriminator=str, avatar=(str, type(None)), global_name=(str, type(None)))


def metadata(payload):
    fields(payload, id=str, type=int, user=dict, authorizing_integration_owners=dict)
    user(payload['user'])
    if payload['type'] == 3:
        fields(payload, interacted_message_id=str)
    if payload['type'] == 5:
        metadata(payload['triggering_interaction_metadata'])


def message(payload):
    fields(
        payload,
        id=str,
        channel_id=str,
        author=dict,
        content=str,
        timestamp=str,
        edited_timestamp=(str, type(None)),
        tts=bool,
        mention_everyone=bool,
        mentions=list,
        mention_roles=list,
        attachments=list,
        embeds=list,
        pinned=bool,
        type=int,
        flags=int,
        components=list,
    )
    user(payload['author'])
    for item in payload['mentions']:
        user(item)
    for item in payload['attachments']:
        fields(item, id=str, filename=str, size=int, url=str, proxy_url=str)
    if 'interaction_metadata' in payload:
        fields(payload, application_id=str, webhook_id=str)
        metadata(payload['interaction_metadata'])


def interaction(payload):
    fields(
        payload,
        id=str,
        application_id=str,
        type=int,
        token=str,
        version=int,
        app_permissions=str,
        entitlements=list,
        authorizing_integration_owners=dict,
        attachment_size_limit=int,
    )
    assert payload['version'] == 1
    if 'guild_id' in payload:
        assert 'user' not in payload
        fields(payload['member'], user=dict, permissions=str)
        user(payload['member']['user'])
    else:
        user(payload['user'])
    kind = payload['type']
    if kind != 1:
        fields(payload, data=dict, locale=str)
    if kind in (2, 4):
        fields(payload['data'], id=str, name=str, type=int)
    if kind == 3:
        fields(payload['data'], custom_id=str, component_type=int, id=int)
        if payload['data']['component_type'] in (3, 5, 6, 7, 8):
            fields(payload['data'], values=list)
    if kind == 5:
        fields(payload['data'], custom_id=str, components=list)
    if 'message' in payload:
        assert kind in (3, 5)
        message(payload['message'])
    else:
        assert kind != 3


def schema(path, status, headers, body):
    if status == 204:
        assert body is None
        return
    assert headers['Content-Type'] == 'application/json'
    if status >= 400:
        fields(body, code=int, message=str)
    elif path.endswith('/callback'):
        fields(body, interaction=dict)
        fields(body['interaction'], id=str, type=int)
        if 'response_message_id' in body['interaction']:
            fields(
                body['interaction'], response_message_id=str, response_message_loading=bool, response_message_ephemeral=bool
            )
        if 'resource' in body:
            resource = body['resource']
            if resource['type'] == 12:
                fields(resource['activity_instance'], id=str)
            else:
                assert resource['type'] in (4, 7)
                message(resource['message'])
                assert body['interaction']['response_message_id'] == resource['message']['id']
    elif '/commands' in path:
        for cmd in body if isinstance(body, list) else [body]:
            fields(
                cmd,
                id=str,
                application_id=str,
                name=str,
                type=int,
                version=str,
                description=str,
                default_member_permissions=(str, type(None)),
            )
    elif path.endswith('users/@me'):
        user(body)
    elif path.endswith('applications/@me'):
        fields(
            body,
            id=str,
            name=str,
            icon=(str, type(None)),
            description=str,
            bot_public=bool,
            bot_require_code_grant=bool,
            verify_key=str,
            flags=int,
        )
    else:
        message(body)


def paths(event):
    callback = f'/interactions/{event["id"]}/{event["token"]}/callback'
    webhook = f'/webhooks/{event["application_id"]}/{event["token"]}'
    return callback, webhook, webhook + '/messages/@original'


def send(api, method, path, data=None, status=200, code=None, at: float = 0, **query) -> Any:
    actual, headers, result = api.request(method, path, query, data, lambda: at)
    schema(path, actual, headers, result)
    assert actual == status, (actual, result)
    if code is not None:
        assert result['code'] == code
        api.assert_clean(code)
    return result


def store(api, age):
    (response,) = api.responses.values()
    original = api.messages.get(response.original)
    flags = original['flags'] if original else 0
    state = 0 if not original else 1 if flags & 128 else {'initial': 2, 'edited': 3}[original['content']]
    assert len(api.messages) == len(response.followups) + bool(original)
    return age, response.accepted, state, flags & ~128, len(response.followups)


def step(api, age, i):
    if i == 12:
        return age + 1, (i, 0, 0, 0, 0, 0)
    (response,) = api.responses.values()
    callback, hook, original = paths(response.event)
    flags = 64 if i in (2, 4, 11) else 0
    query = {}
    if i <= 6:
        method, path = 'POST', callback
        kind = (0, 4, 4, 5, 5, 4, 7)[i]
        data = {'type': kind, 'data': {'flags': flags}}
        if kind == 4:
            data['data']['content'] = 'initial'
        if i != 5:
            query['with_response'] = '1'
    elif i <= 9:
        method, path = ('GET', 'PATCH', 'DELETE')[i - 7], original
        data = {'content': 'edited'} if i == 8 else None
    else:
        method, path, data = 'POST', hook, {'content': 'edited', 'flags': flags}
    status, headers, body = api.request(method, path, query, data, lambda: (0, 4, 901)[age])
    schema(path, status, headers, body)
    if status != 200:
        code = body['code'] if body else 0
        api.assert_clean(*([code] if code else []))
        return age, (i, status, code, 0, 0, 0)
    if i <= 6:
        info = body['interaction']
        assert (info['id'], info['type']) == (response.event['id'], 2)
        assert info['response_message_id'] == response.original
        assert info['response_message_loading'] == (i in (3, 4))
        assert info['response_message_ephemeral'] == bool(flags)
        if 'resource' not in body:
            return age, (i, status, 0, 3, 0, flags)
        assert body['resource']['type'] == 4
        body = body['resource']['message']
    resource = 1 if body['id'] == response.original else 2
    state = {'': 1, 'initial': 2, 'edited': 3}[body['content']]
    assert bool(body['flags'] & 128) == (state == 1)
    return age, (i, status, 0, resource, state, body['flags'] & ~128)


def branch(api):
    # Writes replace messages. Copy only mutable stores and the one response.
    other = copy(api)
    (token,) = api.responses
    response = copy(api.responses[token])
    response.followups = response.followups.copy()
    other.responses = {token: response}
    other.messages = api.messages.copy()
    other.events, other.requests, other.violations = [], [], []
    return other


def test_tlc_graph():
    graph = Path(__file__).resolve().parents[1] / 'specs' / 'fakes-interactions' / 'graph.txt'
    outputs, rows = graph.read_text().strip().split('\n\n')
    alphabet = [tuple(map(int, line.split())) for line in outputs.splitlines()]
    states, edges = [], {}
    for index, line in enumerate(rows.splitlines()):
        state = line.split()
        states.append(tuple(map(int, state[:5])))
        successors = [tuple(map(int, edge.split('/'))) for edge in state[6:]]
        for last in map(int, state[5].split(',')):
            edges[index, last] = successors
    api = Interactions()
    interaction(api.deliver(lambda: 0, owners={'1': '1'}))
    todo = {(0, 0): api}
    seen = set()
    compared = 0
    while todo:
        node, api = todo.popitem()
        seen.add(node)
        age = states[node[0]][0]
        assert store(api, age) == states[node[0]]
        expected = {alphabet[out][0]: (out, target) for out, target in edges[node]}
        assert sorted(expected) == list(range(1, 12 if age == 2 else 13))
        for op, (out, target) in expected.items():
            other = branch(api)
            new_age, actual = step(other, age, op)
            assert actual == alphabet[out], (node, op)
            assert store(other, new_age) == states[target], (node, op)
            if (target, out) not in seen:
                todo.setdefault((target, out), other)
            compared += 1
    assert seen == edges.keys()
    assert (len(seen), compared) == (1706, 19860)


def test_delivery_and_cleanup():
    with pytest.raises(AssertionError, match='Unknown route'):
        with Interactions() as api:
            api.request('GET', '/missing', {}, None, lambda: 0)
    with Interactions(late_code=10062, expired_code=50027, inclusive=False, loading_get=False) as api:
        for route in ('/users/@me', '/oauth2/applications/@me', '/applications/@me'):
            assert send(api, 'GET', route)['id'] == '1'
        event = api.deliver(lambda: 0, guild_id=2)
        interaction(event)
        twin = api.replay(event['token'])
        assert event == twin and event is not twin
        callback, hook, original = paths(twin)
        send(api, 'POST', callback, dict(type=5), 204)
        send(api, 'GET', original, None, 404, 10008)
        send(api, 'POST', callback, dict(type=5), 404, 10062, at=3)
        send(api, 'POST', hook, dict(content='hi'), 401, 50027, at=900)
        send(api, 'POST', callback.replace(event['id'], '0', 1), {}, 404, 10062)
        assert api.requests[-1][-1] == 404
        assert api.responses[twin['token']].accepted == 5


def test_followups():
    with Interactions() as api:
        callback, hook, original = paths(api.deliver(lambda: 0))
        for flag in (4, 128, 4096, 32768, True):
            send(api, 'POST', callback, dict(type=5, data={'flags': flag}), 400, 50035)
        for flag in (1, 128, True):
            send(api, 'POST', callback, dict(type=4, data=dict(flags=flag, content='bad')), 400, 50035)
        send(api, 'POST', callback, dict(type=5, data={'flags': 64}), 204)
        for override in ('username', 'avatar_url'):
            send(api, 'POST', hook, {override: 'no', 'content': 'a'}, 400, 50035)
        send(api, 'POST', hook, dict(content='a'), 400, 50035, thread_id='1')
        send(api, 'POST', hook, dict(content='a', flags=8192), 400, 50035)
        first = send(api, 'PATCH', original, dict(content='private', flags=0))
        assert first['flags'] == 64 and not api.events
        send(api, 'GET', CHANNEL + '/' + first['id'], None, 404, 10008)
        for _ in range(7):
            follow = send(api, 'POST', hook, dict(content='hi', flags=4096), wait='false')
            assert follow['interaction_metadata']['original_response_message_id'] == first['id']
            path = hook + '/messages/' + follow['id']
            assert send(api, 'GET', path) == follow
            assert send(api, 'PATCH', path, dict(content='bye'))['content'] == 'bye'
            send(api, 'DELETE', path, None, 204)
            send(api, 'GET', path, None, 404, 10008)
        other, other_hook, _ = paths(api.deliver(lambda: 0))
        send(api, 'POST', other, dict(type=5), 204)
        other_message = send(api, 'POST', other_hook, dict(content='a'))
        send(api, 'GET', hook + '/messages/' + other_message['id'], None, 404, 10008)


@pytest.mark.parametrize('kind,allowed', [(1, [1]), (2, [4, 5, 9]), (3, [4, 5, 6, 7, 9]), (4, [8]), (5, [4, 5])])
def test_callback_matrix(kind, allowed):
    with Interactions() as api:
        for code in (1, 2, 4, 5, 6, 7, 8, 9, 10, 12):
            if kind == 3:
                msg = send(api, 'POST', CHANNEL, dict(components=[ROW]))
                event = api.click(lambda: 0, msg['id'], 'ok')
            elif kind == 5:
                opening = api.deliver(lambda: 0)
                send(api, 'POST', paths(opening)[0], dict(type=9, data=MODAL), 204)
                event = api.submit(lambda: 0, opening['token'], {'name': 'A'})
                assert 'message' not in event
            else:
                event = api.deliver(lambda: 0, kind=kind)
            interaction(event)
            data = {4: dict(content='a'), 7: dict(content='b'), 8: dict(choices=[]), 9: MODAL}.get(code, {})
            callback, _, original = paths(event)
            if code not in allowed:
                send(api, 'POST', callback, dict(type=code, data=data), 400, 50035)
            else:
                result = send(api, 'POST', callback, dict(type=code, data=data), with_response='True')
                assert result['interaction']['type'] == kind
                assert ('resource' in result) == (code in (4, 7))
                if code in (6, 7):
                    assert send(api, 'GET', original)['id'] == event['message']['id']


def test_modals_and_selections():
    with Interactions() as api:
        select = dict(type=3, custom_id='sel', options=[dict(label='a', value='a')])
        msg = send(api, 'POST', CHANNEL, dict(components=[ROW, dict(type=1, components=[select])]))
        event = api.click(lambda: 0, msg['id'], 'sel', values=['a'])
        interaction(event)
        assert event['data']['values'] == ['a']
        callback = paths(event)[0]
        for change in (
            dict(components=[]),
            dict(components=[LABEL] * 6),
            dict(components=[ROW]),
            dict(custom_id=''),
            dict(title='x' * 46),
            dict(custom_id='x' * 101),
            dict(components=[dict(LABEL, label='x' * 46)]),
        ):
            send(api, 'POST', callback, dict(type=9, data={**MODAL, **change}), 400, 50035)
        for change in (
            dict(min_length=-1),
            dict(max_length=4001),
            dict(value='x' * 4001),
            dict(placeholder='x' * 101),
            dict(disabled=False),
            dict(style=3),
        ):
            bad = dict(LABEL, component={**LABEL['component'], **change})
            send(api, 'POST', callback, dict(type=9, data=dict(MODAL, components=[bad])), 400, 50035)
        modal = dict(MODAL, components=[LABEL, dict(LABEL, component=select)])
        send(api, 'POST', callback, dict(type=9, data=modal), 204)
        for code in (6, 7):
            submitted = api.submit(lambda: 0, event['token'], dict(name='A', sel=['a']))
            interaction(submitted)
            assert submitted['message'] == msg
            assert submitted['data']['components'][0]['component']['value'] == 'A'
            update, _, original = paths(submitted)
            send(api, 'POST', update, dict(type=code, data={} if code == 6 else {'content': 'abc'}), 204)
            assert send(api, 'GET', original)['id'] == msg['id']
        assert api.messages[msg['id']]['content'] == 'abc'
        assert event['message']['content'] == ''
        disabled = dict(ROW, components=[dict(BUTTON, disabled=True)])
        send(api, 'PATCH', CHANNEL + '/' + msg['id'], dict(components=[disabled]))
        with pytest.raises(Invalid):
            api.click(lambda: 0, msg['id'], 'ok')
        assert [e for e, _ in api.events] == ['MESSAGE_CREATE', 'MESSAGE_UPDATE', 'MESSAGE_UPDATE']


def test_feature_gates_and_autocomplete():
    with Interactions(activities=True, monetized=True, legacy_modal=True) as api:
        for kind in (10, 12):
            cb = paths(api.deliver(lambda: 0))[0]
            result = send(api, 'POST', cb, dict(type=kind), with_response='true')
            if kind == 12:
                assert result['resource']['activity_instance']['id'] == result['interaction']['activity_instance_id']
        cb = paths(api.deliver(lambda: 0, kind=4))[0]
        choice = dict(name='abc', value='abc')
        send(api, 'POST', cb, dict(type=8, data=dict(choices=[choice] * 26)), 400, 50035)
        send(api, 'POST', cb, dict(type=8, data=dict(choices=[choice] * 25)), 204)
        cb = paths(api.deliver(lambda: 0))[0]
        send(
            api, 'POST', cb, dict(type=9, data=dict(MODAL, components=[dict(type=1, components=[LABEL['component']])])), 204
        )


def test_component_limits():
    def row(*items):
        return dict(type=1, components=list(items))

    def button(i):
        return dict(BUTTON, custom_id=str(i))

    with Interactions() as api:
        select = dict(type=3, custom_id='s', options=[dict(label='a', value='a')])
        for rows in (
            [row(button(i)) for i in range(6)],
            [row(*(button(i) for i in range(6)))],
            [row(BUTTON, select)],
            [row(BUTTON, BUTTON)],
            [row(button(''))],
            [row(button('a' * 101))],
            [row(dict(BUTTON, label='a' * 81))],
            [row(dict(BUTTON, style=5, url='https://example.org'))],
            [row(dict(type=2, style=6, label='a', sku_id='1'))],
            [row(dict(BUTTON, url='a'))],
            [row(dict(select, options=select['options'] * 26))],
            [row(dict(select, placeholder='x' * 151))],
            [row(dict(select, max_values=26))],
            [row(dict(type=5, custom_id='x', default_values=[]))],
            [dict(type=10, content='v2')],
        ):
            send(api, 'POST', CHANNEL, dict(components=rows), 400, 50035)
        text = dict(type=10, content='a')
        for items in (
            [dict(type=17, components=[text] * 40)],
            [dict(text, content='x' * 2001)] * 2,
            [dict(type=9, components=[text] * 4, accessory=BUTTON)],
            [dict(text, id=1)] * 2,
            [dict(type=12, items=[])],
            [dict(type=13, file={'url': 'http://bad'})],
            [dict(type=24, items=[])],
            [dict(type=17, components=[dict(type=17)])],
            [row(dict(type=25, groups=[]))],
        ):
            send(api, 'POST', CHANNEL, dict(components=items, flags=32768), 400, 50035)
        panel: Any = [dict(type=17, components=[dict(text, id=1), dict(text, id=0)] + [dict(text) for _ in range(37)])]
        result = send(api, 'POST', CHANNEL, dict(components=panel, flags=32768))
        container = result['components'][0]
        assert container['id'] == 2 and container['components'][-1]['id'] == 40
        assert panel[0]['components'][1]['id'] == 0
        route = CHANNEL + '/' + result['id']
        assert send(api, 'PATCH', route, dict(flags=0))['flags'] == 32768
        send(api, 'PATCH', route, dict(content='oops'), 400, 50035)
        send(api, 'DELETE', route, None, 204)
        send(api, 'GET', route, None, 404, 10008)


def test_message_rules():
    with Interactions() as api:
        send(api, 'POST', CHANNEL, {}, 400, 50006)
        for bad in (
            dict(content='a' * 2001),
            dict(embeds=[{}] * 11),
            dict(embeds=[dict(description='a' * 3001)] * 2),
            dict(embeds=[dict(title='a' * 257)]),
            dict(embeds=[dict(fields=[dict(name='a', value='x')] * 26)]),
            dict(content='x', flags=64),
            dict(content='x', flags=32768),
            dict(content='x', nonce='x' * 26),
            dict(content='x', allowed_mentions=dict(parse=['roles'], roles=['1'])),
            dict(content='x', allowed_mentions=dict(users=['1'] * 101)),
        ):
            send(api, 'POST', CHANNEL, bad, 400, 50035)
        text = '<@1> <@&2> @everyone'
        msg = send(api, 'POST', CHANNEL, dict(content=text))
        assert msg['mention_everyone'] and msg['mention_roles'] == ['2'] and msg['mentions'][0]['id'] == '1'
        route = CHANNEL + '/' + msg['id']
        assert send(api, 'GET', route) == msg
        assert send(api, 'POST', CHANNEL, dict(content='ok', message_reference=dict(message_id=msg['id'])))['type'] == 19
        send(api, 'PATCH', route, dict(flags=32768, components=[dict(type=10, content='a')]), 400, 50035)
        new = send(api, 'PATCH', route, dict(content=None, flags=32768, components=[dict(type=10, content='<@3>')]))
        assert new['content'] == '' and new['mentions'][0]['id'] == '3' and not new['mention_everyone']
        callback = paths(api.deliver(lambda: 0))[0]
        response = send(api, 'POST', callback, dict(type=4, data=dict(content=text)), with_response=1)['resource']['message']
        assert not response['mention_everyone'] and response['mentions'] and not response['mention_roles']
        send(api, 'POST', CHANNEL, dict(flags=8192), 400, 50160)
        file = dict(id=0, filename='test.ogg')
        send(api, 'POST', CHANNEL, dict(flags=8192, attachments=[file]), 400, 50161)
        audio = dict(file, duration_secs=1.0, waveform='AA==')
        send(api, 'POST', CHANNEL, dict(flags=8192, attachments=[audio], content='x'), 400, 50159)
        voice = send(api, 'POST', CHANNEL, dict(flags=8192, attachments=[audio]))
        send(api, 'PATCH', CHANNEL + '/' + voice['id'], dict(content='x'), 400, 50162)


def test_command_transactions():
    with Interactions() as api:
        menu = dict(name='Go Here', type=2)
        items = [COMMAND, menu, dict(menu, type=3), dict(name='Launch', type=4, description='a')]
        result = send(api, 'PUT', COMMANDS, items)
        assert [item['type'] for item in result] == [1, 2, 3, 4]
        send(api, 'PUT', GUILD, items, 400, 50035)
        guild = send(api, 'PUT', GUILD, items[:3])
        assert all(item['guild_id'] == '2' for item in guild)
        send(api, 'PUT', COMMANDS, [COMMAND, COMMAND], 400, 40041)
        assert send(api, 'GET', COMMANDS) == result
        assert send(api, 'PUT', COMMANDS, []) == []
        send(api, 'PUT', COMMANDS, [COMMAND, COMMAND], 400, 40041)
        assert send(api, 'GET', COMMANDS) == []
        assert send(api, 'GET', GUILD) == guild
        cmd = send(api, 'POST', COMMANDS, COMMAND, 201)
        renamed = send(api, 'POST', COMMANDS, dict(COMMAND, description='new'))
        assert cmd['id'] == renamed['id'] and cmd['version'] != renamed['version']
        path = COMMANDS + '/' + cmd['id']
        assert send(api, 'PATCH', path, dict(name='renamed'))['description'] == 'new'
        assert send(api, 'GET', path)['name'] == 'renamed'
        send(api, 'DELETE', path, None, 204)
        send(api, 'GET', path, None, 404, 10063)
        for kind, limit in ((1, 100), (2, 15), (3, 15), (4, 1)):
            batch = [dict(type=kind, name=str(i), description='a' if kind in (1, 4) else '') for i in range(limit + 1)]
            send(api, 'PUT', COMMANDS, batch, 400, 30032)
            assert len(send(api, 'PUT', COMMANDS, batch[:-1])) == limit


def test_command_validation():
    with Interactions() as api:
        option = dict(COMMAND, type=3)
        choice = dict(name='x' * 100, value='x' * 100)
        for changes in (
            dict(name=''),
            dict(name='A'),
            dict(name='a b'),
            dict(name='a' * 33),
            dict(name='!'),
            dict(description=''),
            dict(description='x' * 101),
            dict(type=2),
            dict(handler=1),
            dict(name_localizations={'fr': 'A'}),
            dict(type=2, description='', options=[]),
            dict(options=[dict(option, name=str(i)) for i in range(26)]),
            dict(options=[option, option]),
            dict(options=[option, dict(option, name='b', required=True)]),
            dict(options=[dict(option, type=1, options=[dict(option, type=1)])]),
            dict(options=[dict(option, choices=[choice], autocomplete=True)]),
            dict(options=[dict(option, choices=[choice] * 26)]),
            dict(options=[dict(option, max_length=6001)]),
            dict(options=[dict(option, choices=[dict(choice, value='x' * 101)])]),
            dict(options=[dict(option, type=11, file_types=['bad'])]),
            dict(options=[dict(option, name=str(i), choices=[choice] * 25) for i in range(2)]),
        ):
            send(api, 'PUT', COMMANDS, [{**COMMAND, **changes}], 400, 50035)
        for n in range(2):
            batch = [dict(COMMAND, name=f'名字{n}_{i}') for i in range(100)]
            send(api, 'PUT', COMMANDS, batch)
            send(api, 'PUT', COMMANDS, batch)
        send(api, 'POST', COMMANDS, dict(name='Menu', type=2), 400, 30034)
        send(api, 'POST', COMMANDS, dict(name='Menu', type=2), 201, at=86400)


def test_extended_components():
    with Interactions() as api:
        text = dict(type=10, content='body')
        action = dict(type=26, custom_id='act', label='Action')
        menu = dict(type=25, groups=[dict(components=[action])])
        section = dict(type=9, components=[text], accessory=menu)
        collapse = dict(type=24, items=[dict(label='Details', components=[section])])
        panel = send(api, 'POST', CHANNEL, dict(components=[collapse], flags=32768))
        click = api.click(lambda: 0, panel['id'], 'act')
        assert click['data']['component_type'] == 26
        for bad in (
            dict(type=14, spacing=3),
            dict(type=17, components=[], accent_color=-1),
            dict(section, accessory=dict(type=11, media={'url': 'x'}, description='x' * 1025)),
            dict(
                section,
                accessory=dict(
                    menu,
                    groups=[
                        dict(components=[dict(action, custom_id=str(i)) for i in range(5)]),
                        dict(components=[dict(action, custom_id=str(i)) for i in range(5, 9)]),
                    ],
                ),
            ),
        ):
            send(api, 'POST', CHANNEL, dict(components=[bad], flags=32768), 400, 50035)
        option = dict(label='foo', value='yes')
        items = [
            dict(type=21, custom_id='radio', options=[option, dict(option, value='no')]),
            dict(type=22, custom_id='group', options=[option]),
            dict(type=23, custom_id='check'),
            dict(type=28, custom_id='rgb'),
        ]
        cb = paths(click)[0]
        for invalid in (
            dict(items[0], options=[option]),
            dict(items[1], options=[]),
            dict(items[3], default=2**24),
            dict(type=19, custom_id='u', max_values=11),
            dict(type=19, custom_id='u', min_values=0),
            dict(type=19, custom_id='u', file_types=['.py'] * 11),
        ):
            send(api, 'POST', cb, dict(type=9, data=dict(MODAL, components=[dict(LABEL, component=invalid)])), 400, 50035)
        modal = dict(MODAL, components=[dict(LABEL, component=item) for item in items] + [text])
        send(api, 'POST', cb, dict(type=9, data=modal), 204)
        form = api.submit(lambda: 0, click['token'], dict(radio='no', group=['yes'], check=True, rgb=0x112233))
        interaction(form)
        assert form['data']['components'][3]['component']['value'] == 0x112233
        answer = send(api, 'POST', paths(form)[0], dict(type=4, data=dict(content='done')), with_response='1')
        assert answer['resource']['message']['interaction_metadata']['triggering_interaction_metadata']['id'] == click['id']


def test_edits_and_policies():
    with Interactions(accept_null_content=True, count_completion=True) as api:
        event = api.deliver(lambda: 0, owners={'1': '1'})
        cb, hook, original = paths(event)
        send(api, 'POST', cb, dict(type=5), 400, 50035, with_response='yes')
        send(api, 'POST', cb, dict(type=5), 204, with_response='false')
        first = send(api, 'POST', hook, dict(content='a', embeds=[dict(title='title')]))
        assert send(api, 'PATCH', original, dict(flags=4))['embeds'] == []
        assert send(api, 'PATCH', original, dict(flags=0))['embeds'] == first['embeds']
        send(api, 'PATCH', original, dict(poll={'question': {}}), 400, 50035)
        for _ in range(4):
            send(api, 'POST', hook, dict(content=None, embeds=[dict(title='title')]))
        send(api, 'POST', hook, dict(content='no'), 400, 40094)
        private = send(api, 'POST', CHANNEL, dict(content='a', components=[ROW]))
        send(api, 'GET', '/channels/2/messages/' + private['id'], None, 404, 10008)
        send(api, 'POST', CHANNEL, dict(message_reference=dict(message_id='1'), content='a'), 404, 10008)
        send(api, 'POST', CHANNEL, dict(attachments=[dict(id=0, filename='f')] * 11), 400, 50035)
        send(api, 'POST', CHANNEL, dict(attachments=[dict(id=0, filename='f', description='x' * 1025)]), 400, 50035)
        file = send(api, 'POST', CHANNEL, dict(attachments=[dict(id=0, filename='f')]))
        attachment = file['attachments'][0]
        update = send(
            api, 'PATCH', CHANNEL + '/' + file['id'], dict(attachments=[dict(id=attachment['id'], description='y')])
        )
        assert update['attachments'] == [dict(attachment, description='y')]


def test_command_fields():
    with Interactions() as api:
        for extra in (
            dict(nsfw=1),
            dict(default_member_permissions=2),
            dict(contexts=[3]),
            dict(integration_types=[2]),
            dict(options=[dict(COMMAND, type=4, min_value=-(2**53))]),
            dict(options=[dict(COMMAND, type=10, max_value=2**53 + 1)]),
            dict(options=[dict(COMMAND, type=4, choices=[dict(name='big', value=2**53)])]),
        ):
            send(api, 'POST', COMMANDS, {**COMMAND, **extra}, 400, 50035)
        cmd = send(api, 'POST', COMMANDS, dict(COMMAND, name_localizations={'fr': 'aller'}), 201)
        assert send(api, 'GET', COMMANDS, with_localizations='1') == [cmd]
        assert 'name_localizations' not in send(api, 'GET', COMMANDS)[0]
        send(api, 'GET', '/applications/2/commands', None, 404, 10002)
        send(api, 'PUT', COMMANDS, [cmd, cmd], 400, 40041)
        assert send(api, 'PUT', COMMANDS, [dict(cmd, name='new')])[0]['id'] == cmd['id']
