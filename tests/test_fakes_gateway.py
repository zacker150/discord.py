"""Gateway boundaries, including measurements from specs/discord-behaviour.md, Gateway sections 4 and 5."""

from __future__ import annotations

import json
import math
from typing import Optional
import pytest

from fakes import payloads as p
from fakes.gateway import Gateway, Policy, PRIVILEGED, FATAL, RECONNECT, VALID
from fakes.messages import MessageStore


def send(c, op, data):
    c.receive(json.dumps(dict(op=op, d=data)))
    return c.out[-1]


def login(gw, **options):
    c = gw.connect()
    data = dict(token='test', intents=0, properties=dict(os='test', browser='test', device='test'))
    data.update(options)
    send(c, 2, data)
    return c


def resume(gw, url=None, seq: Optional[int] = 1):
    c = gw.connect(url or gw.resume_url)
    send(c, 6, dict(token='test', session_id='1', seq=seq))
    return c


@pytest.mark.parametrize('code', [4000, 4001, 4002, 4003, 4004, 4005, 4007, 4008, 4009, 4010, 4011, 4012, 4013, 4014, 1006])
def test_disconnect(code):
    gw = Gateway(lambda: 0)
    c = login(gw)
    c.close(code)
    assert c.out[-1] == code
    if code >= 4000:
        assert (code in FATAL) == (code in [4004, 4010, 4011, 4012, 4013, 4014])
        assert (code in RECONNECT) == (code not in FATAL)
    r = resume(gw)
    if code in (4000, 4002, 4003, 4008, 1006):
        assert r.out[-1]['t'] == 'RESUMED'
    else:
        assert r.out[-1] == dict(op=9, d=False, t=None, s=None)
    assert gw.limit()['remaining'] == 999
    gw.check()


@pytest.mark.parametrize('code', [1000, 1001, 1006, 4000, 4009, 4014])
def test_client_disconnect(code):
    gw = Gateway(lambda: 0)
    c = login(gw)
    c.close(code, client=True)
    assert (resume(gw).session is None) == (code in (1000, 1001))
    gw.check()


def test_parameters():
    t = 0
    gw = Gateway(lambda: t, policy=Policy(lifetime=60))
    assert gw.connect(gw.url + '?v=9').out[0]['op'] == 10
    assert gw.connect(gw.url + '?v=5').out == [4012]
    assert gw.connect(gw.url + '?encoding=bson').out == [4002]
    assert gw.connect(gw.url + '?compress=zlib').out == [4002]
    assert gw.connect(gw.url + '?compress=random').out == [4002]
    assert gw.connect(first=7).out == [dict(op=7, d=None, s=None, t=None)]
    c = gw.connect(gw.url + '?v=10')
    send(c, 2, dict(token='test', intents=0, properties=dict(os='', browser='', device='')))
    assert c.out[1]['d']['resume_gateway_url'] == gw.resume_url
    c.close()
    assert resume(gw, gw.resume_url + '?v=9').out[-1] == dict(op=9, d=False, t=None, s=None)
    r = resume(gw, gw.url + '?v=10')
    assert r.session is c.session
    r.close()
    t = 60
    assert resume(gw).out[-1]['d'] is False
    gw.check(
        'version',
        'encoding or compression',
        'encoding or compression',
        'encoding or compression',
        'resume parameters',
    )


def test_heartbeat_deadline():
    for interval, timeout in [(20, 1.02), (50, 1.05), (13750, 20), (82500, 120)]:
        gw = Gateway(lambda: 0, interval=interval)
        assert gw.connect().deadline == timeout


def test_heartbeat():
    t = 0
    gw = Gateway(lambda: t, interval=1500, timeout=1.5)
    c = login(gw)
    assert c.out[0] == dict(op=10, d={'heartbeat_interval': 1500}, s=None, t=None)
    t = 1.5
    assert send(c, 1, 1) == dict(op=11, d=None, s=None, t=None)
    c.signal(1)
    assert c.owed and c.out[-1]['op'] == 1
    t = 2
    send(c, 1, 0)
    assert not c.owed
    t = 3.5
    gw.tick()
    assert c.open
    t = math.nextafter(t, 4)
    gw.tick()
    assert c.out[-1] == 1000
    assert resume(gw).session is c.session
    gw.check('heartbeat sequence', 'heartbeat timeout')


@pytest.mark.parametrize(
    'options,code',
    [
        (dict(token='other'), 4004),
        (dict(properties={}), 4001),
        (dict(compress=1), 4001),
        (dict(compress='yes'), 4001),
        (dict(capabilities='a'), 4001),
        (dict(large_threshold=49), 4001),
        (dict(large_threshold=251), 4001),
        (dict(presence={}), 4001),
        (dict(shard=[2, 2]), 4010),
        (dict(shard=[0]), 4010),
        (dict(shard=[False, 1]), 4010),
        (dict(intents=1 << 17), 4013),
        (dict(intents=-1), 4013),
        (dict(intents=True), 4013),
        (dict(intents=2), 4014),
        (dict(intents=256), 4014),
        (dict(intents=32768), 4014),
    ],
)
def test_login_errors(options, code):
    gw = Gateway(lambda: 0)
    c = login(gw, **options)
    assert not c.open and c.out[-1] == code and gw.violations


def test_sharding_required():
    gw = Gateway(lambda: 0, [dict(id=str(i)) for i in range(1, 2501)])
    assert login(gw).out[-1] == 4011
    gw.guilds['2501'] = dict(id='2501')
    assert login(gw, shard=[0, 2]).out[-1] == 4011
    gw.shard_multiple = 4
    assert login(gw, shard=[0, 3]).out[-1] == 4010
    gw.check('sharding required', 'sharding required', 'shard')


def test_rates():
    t = 0
    gw = Gateway(lambda: t, max_concurrency=2)
    a, b = (login(gw, shard=[i, 2]) for i in range(2))
    d = dict(activities=[], since=None, afk=False, status='online')
    # IDENTIFY and 119 presence updates fill each connection's budget.
    for c in (a, b):
        for _ in range(121):
            assert send(c, 1, 1)['op'] == 11
        for _ in range(119):
            send(c, 3, d)
        assert c.open
        assert send(c, 1, 1)['op'] == 11
    t = math.nextafter(60, 0)
    assert send(a, 3, d) == 4008
    t = 60
    send(b, 3, d)
    assert b.open
    gw.check('event rate')


def test_presence_rate():
    gw = Gateway(lambda: 0)
    c = login(gw)
    d = dict(activities=[], since=None, afk=False, status='online')
    for _ in range(5):
        send(c, 3, d)
    send(c, 3, dict(d, status='idle'))
    assert c.open and c.session and c.session.presence == d
    gw.check()


def test_day():
    t = 0
    gw = Gateway(lambda: t)
    for i in range(999):
        t = i * 5
        assert login(gw).session
    assert gw.limit() == dict(total=1000, remaining=1, reset_after=(86400 - t) * 1000, max_concurrency=1)
    t += 5
    assert login(gw).out[-1] == 4004 and gw.revoked
    assert not any(s.alive for s in gw.sessions.values())
    assert not any(c.open for c in gw.connections)
    t = 86400
    assert gw.limit()['remaining'] == 1
    assert login(gw).out[-1] == 4004
    gw.check('daily identifies', 'authentication')


def test_buckets():
    t = 0
    gw = Gateway(lambda: t, max_concurrency=2)
    a = login(gw, shard=[0, 4])
    b = login(gw, shard=[1, 4])
    assert a.session and b.session
    t = math.nextafter(5, 0)
    assert login(gw, shard=[2, 4]).out[-1] == dict(op=9, d=False, s=None, t=None)
    t = 5
    assert login(gw, shard=[2, 4]).session
    t = 10
    assert login(gw, shard=[3, 8]).session
    gw.check('identify rate', 'shard order')


def test_guild_changes():
    t = 0
    gw = Gateway(lambda: t, [p.guild(1), p.unavailable_guild(1 << 22)], max_concurrency=2)
    a = login(gw, intents=1, shard=[0, 2])
    b = login(gw, intents=1, shard=[1, 2])
    assert [m['t'] for m in a.out] == [None, 'READY', 'GUILD_CREATE']
    assert a.out[1]['d']['guilds'] == [dict(id='1', unavailable=True)]
    assert b.out[1]['d']['shard'] == [1, 2]
    assert b.out[2]['t'] == 'GUILD_DELETE'
    gw.delete(1, outage=True)
    assert a.out[-1]['d'] == dict(id='1', unavailable=True)
    gw.available(p.guild(1))
    assert a.out[-1]['t'] == 'GUILD_CREATE' and not a.out[-1]['d']['unavailable']
    gw.delete(1, outage=False)
    assert a.out[-1]['d'] == dict(id='1')
    assert len(b.out) == 3
    gw.dispatch('USER_UPDATE', p.user(1))
    assert a.out[-1]['t'] == 'USER_UPDATE' and len(b.out) == 3
    t = 5
    assert login(gw, shard=[0, 2]).out[-1]['d']['guilds'] == []
    gw.check()


def test_intents():
    gw = Gateway(lambda: 0, [p.guild(1)])
    c = login(gw, intents=1 << 9)
    assert c.out[-1]['t'] == 'READY'
    gw.dispatch('MESSAGE_CREATE', p.message(1, content='dm'))
    gw.dispatch('GUILD_MEMBER_UPDATE', dict(user=p.user(2), guild_id='1'))
    assert len(c.out) == 2
    gw.dispatch(
        'GUILD_MEMBER_UPDATE', dict(user=p.user(1), guild_id='1', avatar=None, banner=None, roles=[], joined_at=None)
    )
    assert c.out[-1]['t'] == 'GUILD_MEMBER_UPDATE'
    msg = p.message(
        2,
        guild_id='1',
        author=p.user(2),
        content='text',
        poll={},
        components=[{}],
        embeds=[{}],
        attachments=[dict(id='7', filename='a', size=3, url='url', proxy_url='url')],
    )
    gw.dispatch('MESSAGE_CREATE', msg)
    data = c.out[-1]['d']
    assert data['content'] == '' and 'poll' not in data and data['embeds'] == data['attachments'] == data['components'] == []
    for extra in (dict(mentions=[p.user(1)]), dict(author=p.user(1))):
        gw.dispatch('MESSAGE_CREATE', dict(msg, **extra))
        assert c.out[-1]['d']['content'] == 'text'
    gw.check()


def status(uid, state='online'):
    return dict(user=dict(id=str(uid)), guild_id='1', activities=[], client_status={}, status=state)


@pytest.mark.parametrize(
    'size,intents,expected',
    [
        (50, 257, [1, 2, 3, 4, 5, 6]),
        (51, 257, [1, 2, 3, 4, 5]),
        (75000, 257, [1, 2, 3, 4, 5]),
        (75001, 257, [1, 2]),
        (5, 1, [1, 2]),
    ],
)
def test_initial_members(size, intents, expected):
    members = [p.member(1), p.member(2), p.member(3, nick='a'), p.member(4, roles=['1']), p.member(5), p.member(6)]
    g = p.guild(
        1,
        members=members,
        member_count=size,
        voice_states=[p.voice_state(2, channel_id='3')],
        presences=[status(5), status(2, 'offline')],
    )
    g['voice_states'][0]['guild_id'] = '1'
    gw = Gateway(lambda: 0, [g], privileged=PRIVILEGED)
    data = login(gw, intents=intents).out[-1]['d']
    assert data['large'] == (size > 50)
    assert [int(m['user']['id']) for m in data['members']] == expected
    assert 'guild_id' not in data['voice_states'][0]
    assert data['presences'] == [
        x for x in g['presences'] if int(x['user']['id']) in expected and (size <= 50 or x['status'] != 'offline')
    ]
    gw.check()


def test_members():
    t = 0
    gw = Gateway(
        lambda: t,
        [p.guild(1, members=[p.member(i) for i in range(1, 2002)], member_count=2001, presences=[status(2)]), p.guild(2)],
        privileged=258,
    )
    c = login(gw, intents=258)
    request = dict(guild_id='1', query='', limit=0, nonce='é' * 16, presences=True)
    send(c, 8, request)
    assert [len(m['d']['members']) for m in c.out[2:]] == [1000, 1000, 1]
    for i, m in enumerate(c.out[2:]):
        assert m['s'] == i + 2 and m['t'] == 'GUILD_MEMBERS_CHUNK'
        assert m['d']['nonce'] == request['nonce']
        assert m['d']['chunk_count'] == 3 and m['d']['chunk_index'] == i
        assert m['d']['presences'] == ([status(2)] if i == 0 else [])
    t = 5.25
    b = login(gw, intents=2)
    reply = send(b, 8, request)
    assert reply['t'] == 'RATE_LIMITED'
    assert reply['d'] == dict(opcode=8, retry_after=24.75, meta=dict(guild_id='1', nonce=request['nonce']))
    assert send(b, 8, dict(request, guild_id='2'))['t'] == 'GUILD_MEMBERS_CHUNK'
    d = send(b, 8, dict(guild_id=1, user_ids=[2, 9999], presences=True, nonce='é' * 17))['d']
    assert d == dict(guild_id='1', chunk_index=0, chunk_count=1, members=[p.member(2)], not_found=['9999'])
    assert len(send(c, 8, dict(guild_id=1, user_ids=list(range(1, 105))))['d']['members']) == 100
    assert len(send(c, 8, dict(guild_id=1, query='Us', limit=150))['d']['members']) == 100
    assert send(c, 8, dict(guild_id=1, query='x', limit=1))['d']['members'] == []
    t = 30
    assert send(b, 8, request)['t'] == 'GUILD_MEMBERS_CHUNK'
    gw.check()


@pytest.mark.parametrize(
    'request_data',
    [
        dict(guild_id=1, query='', limit=0),
        dict(guild_id=1, query='a'),
        dict(guild_id=1, user_ids=[True]),
        dict(guild_id=1, user_ids=[1], limit='one'),
        dict(guild_id=[1, 2], query='a', limit=1),
        dict(guild_id=1, user_ids=1, query='a', limit=1),
    ],
)
def test_invalid_members(request_data):
    gw = Gateway(lambda: 0, [p.guild(1)])
    assert send(login(gw), 8, request_data) == 4001
    assert gw.violations


def test_other_requests():
    voice = []

    def update(data):
        voice.append(data)
        return [
            ('VOICE_STATE_UPDATE', p.voice_state(1, guild_id='1', channel_id='2', self_deaf=True)),
            ('VOICE_SERVER_UPDATE', dict(guild_id='1', token='test', endpoint=None)),
        ]

    gw = Gateway(lambda: 0, [p.guild(1, channels=[p.channel(2)])], voice=update)
    c = login(gw, intents=128)
    d = dict(guild_id=1, channel_id=2, self_mute=False, self_deaf=True)
    send(c, 4, d)
    assert voice == [d]
    assert [m['t'] for m in c.out[2:]] == ['VOICE_STATE_UPDATE', 'VOICE_SERVER_UPDATE']
    assert send(c, 4, {}) == 4001
    gw.check('voice')


def test_wire_size():
    gw = Gateway(lambda: 0)
    raw = '{"op":1,"d":null,"text":"é"}'
    c = gw.connect()
    for size in (4096, 4097, 20000):
        c.receive(raw + ' ' * (size - len(raw.encode())))
        assert c.out.pop()['op'] == 11
    gw.check()


def test_protocol_errors():
    gw = Gateway(lambda: 0)
    assert send(gw.connect(), 99, {}) == 4001
    assert send(gw.connect(), 3, {}) == 4003
    c = login(gw)
    assert send(c, 2, {}) == 4005
    assert resume(gw, seq=2).out[-1]['d'] is False
    assert resume(gw).out[-1]['d'] is False
    gw.check('opcode', 'unauthenticated', 'duplicate login')


def test_replay():
    gw = Gateway(lambda: 0)
    c = login(gw)
    c.signal(7)
    assert c.out[-1] == dict(op=7, d=None, t=None, s=None)
    c.signal(9, True)
    assert c.out[-1] == dict(op=9, d=True, t=None, s=None)
    gw.dispatch('USER_UPDATE', p.user(2))
    c.close()
    for i in range(3, 6):
        gw.dispatch('USER_UPDATE', p.user(i))
    r = resume(gw, seq=2)
    assert [e['s'] for e in r.out[1:]] == [3, 4, 5, 6]
    assert [e['d']['id'] for e in r.out[1:-1]] == ['3', '4', '5']
    assert r.out[-1]['t'] == 'RESUMED'
    r.signal(9, False)
    r.close()
    assert resume(gw).out[-1] == dict(op=9, d=False, t=None, s=None)
    gw.check()


def test_extra_fields():
    gw = Gateway(lambda: 0, [dict(p.guild(1), lazy=True)])
    c = login(gw, intents=513)
    assert c.out[-1]['t'] == 'GUILD_CREATE' and c.out[-1]['d']['lazy'] is True
    gw.join(dict(p.guild(2), lazy=False, version=1))
    assert c.out[-1]['d']['version'] == 1
    gw.dispatch('MESSAGE_CREATE', dict(p.message(5, guild_id='1', author=p.user(2)), extra=1))
    assert c.out[-1]['d']['extra'] == 1
    gw.dispatch('READY', dict(c.out[1]['d'], extra='ok'))
    assert c.out[-1]['d']['extra'] == 'ok'
    with pytest.raises(ValueError, match='name'):
        gw.join(dict(p.guild(3), name=123, lazy=True))
    gw.check()


def test_schema():
    gw = Gateway(lambda: 0)
    login(gw)
    with pytest.raises(ValueError, match='username'):
        gw.dispatch('USER_UPDATE', dict(id='1', username=None, avatar=None, global_name=None, discriminator='0'))
    with pytest.raises(ValueError, match='required'):
        gw.dispatch('USER_UPDATE', dict(extra=1))


@pytest.mark.parametrize('intents', [0, 1, 2, 3])
def test_thread_intent(intents):
    gw = Gateway(lambda: 0, privileged=2)
    c = login(gw, intents=intents)
    for uid in ('2', '1'):
        gw.dispatch('THREAD_MEMBERS_UPDATE', dict(id='4', guild_id='1', member_count=1, removed_member_ids=[uid]))
    expected = ['2', '1'] if intents & 2 else ['1'] if intents else []
    assert [e['d']['removed_member_ids'][0] for e in c.out[2:]] == expected
    gw.check()


def test_identity():
    gw = Gateway(lambda: 0, max_concurrency=2)
    original = []
    for i in range(2):
        gw.resume_urls[i] = gw.resume_url + '/' + str(i)
        c = login(gw, shard=[i, 2])
        ready = c.out[1]['d']
        expected = dict(
            session_id=str(i + 1),
            v=6,
            application=dict(id='1', flags=0, flags_new='0'),
            user=p.user(1, bot=True),
            guilds=[],
            shard=[i, 2],
            resume_gateway_url=gw.resume_urls[i],
        )
        assert ready == expected
        original.append(expected)
        c.out[1]['d']['user']['id'] = '7'
        c.close()
    assert gw.limit()['remaining'] == 998
    gw.resume_url = gw.url
    for ready in reversed(original):
        r = gw.connect(ready['resume_gateway_url'])
        assert send(r, 6, dict(session_id=ready['session_id'], seq=1, token='test'))['t'] == 'RESUMED'
        assert r.session and r.session.events[0]['d'] == ready
    assert gw.limit()['remaining'] == 998
    gw.check()


def test_bad_heartbeat():
    for d in (-1, True, '1', []):
        gw = Gateway(lambda: 0)
        assert send(gw.connect(), 1, d) == 4001
        gw.check('heartbeat sequence')
    gw = Gateway(lambda: 0)
    c = gw.connect()
    c.receive('{"op":1,"d":778,"t":"BAD","s":5}')
    assert c.out[-1] == 4002
    gw.check('decode')
    # Before RESUME the old cursor may come from another connection.
    assert send(gw.connect(gw.resume_url), 1, 1)['op'] == 11
    gw.check()


def test_legacy():
    status = login(Gateway(lambda: 0), presence=dict(game=None, status='idle'))
    assert status.session and status.session.presence['activities'] == []
    for game in (None, dict(name='a', type=0)):
        gw = Gateway(lambda: 0)
        c = login(
            gw,
            properties={'$os': 'a', '$browser': 'b', '$device': 'c'},
            presence=dict(status='online', game=game, since=0, afk=False),
        )
        assert c.session and c.session.presence['activities'] == ([game] if game else [])
        gw.check()


def test_windows():
    t = 0
    gw = Gateway(lambda: t)
    c = login(gw)
    for t, value in zip((0, 4, 8, 12, 16), (None, 0.0, 1.5, 0, 'text')):
        d = dict(activities=[], since=value, afk=False, status='online')
        send(c, 3, d)
        assert c.session and c.session.presence == d
    t = 20
    send(c, 3, dict(d, status='idle'))
    assert c.session and c.session.presence['status'] == 'idle'
    for t in (20.6, 21.2, 21.8, 22.4):
        update = dict(d, since=t)
        send(c, 3, update)
        assert c.session.presence == update
    gw.check()


def test_windows_of_a_session():
    """Measured: a resumed session goes on counting, and a new one starts afresh."""
    t = 0
    gw = Gateway(lambda: t)
    c = login(gw)
    d = dict(activities=[], since=None, afk=False, status='online')
    for _ in range(5):
        send(c, 3, d)
    c.close(1006)
    t = 3
    c = resume(gw)
    send(c, 3, dict(d, status='idle'))
    assert c.session and c.session.presence['status'] == 'online'
    t = 20
    send(c, 3, dict(d, status='idle'))
    assert c.session.presence['status'] == 'idle'
    for _ in range(5):
        send(c, 3, d)
    c = login(gw)
    send(c, 3, dict(d, status='idle'))
    assert c.session and c.session.presence['status'] == 'idle'
    gw.check()


def test_presence_legacy_update():
    gw = Gateway(lambda: 0)
    c = login(gw)
    d = dict(game=dict(name='hi', type=0), status='unknown', since={}, afk='text')
    send(c, 3, d)
    assert c.session and c.session.presence == dict(d, status='online', activities=[d['game']])
    gw.check()


def test_activities():
    for changes in ({}, dict(activities=[dict(name='a', type=6)])):
        gw = Gateway(lambda: 0)
        assert send(login(gw), 3, dict(since=None, afk=False, status='online', **changes)) == 4002
        gw.check('presence')


def test_subscriptions():
    for event, body in [
        ('VOICE_STATE_UPDATE', p.voice_state(1, guild_id='1')),
        ('WEBHOOKS_UPDATE', dict(guild_id='1', channel_id='2')),
        ('MESSAGE_POLL_VOTE_ADD', dict(channel_id='2', message_id='3', user_id='4', answer_id=1)),
    ]:
        gw = Gateway(lambda: 0)
        c = login(gw, intents=1 << 24)
        gw.dispatch(event, body)
        assert len(c.out) == 2
        gw.check()
        if event == 'MESSAGE_POLL_VOTE_ADD':
            c.close()
            other = Gateway(lambda: 0, policy=gw.policy)
            direct = login(other, intents=1 << 25)
            other.dispatch(event, body)
            assert direct.out[-1]['t'] == event
            other.check()


def test_selectors():
    gw = Gateway(lambda: 0, [p.guild(1, members=[p.member(1), p.member(2)])], privileged=2)
    c = login(gw, intents=2)
    for ids in ('1', ['1']):
        assert send(c, 8, dict(guild_id=1, user_ids=ids))['d']['members'] == [p.member(1)]
    assert send(c, 8, dict(guild_id=1, query='', limit=1))['d']['members'] == [p.member(1)]
    gw.check()


def test_expiry():
    t = 0
    for lifetime in (10, math.inf):
        gw = Gateway(lambda: t, policy=Policy(lifetime=lifetime))
        c = login(gw)
        c.close(1006, client=True)
        t += 100000
        r = resume(gw)
        assert bool(r.session) == (lifetime == math.inf)
        if r.session:
            r.session.expire()
            assert not r.open and r.out[-1] == 4009
            assert not resume(gw).session
        gw.check()


def test_retention_deadline():
    now = 0
    gw = Gateway(lambda: now, policy=Policy(lifetime=0))
    login(gw).close(1006)
    assert resume(gw).out[-1]['op'] == 9
    gw.check()

    gw = Gateway(lambda: now, policy=Policy(lifetime=5))
    login(gw).close(1006)
    now = 2
    r = resume(gw)
    now = 10
    gw.tick()
    assert r.open and r.session and r.session.alive
    r.close(1006)
    now = 15
    assert resume(gw).out[-1]['op'] == 9
    gw.check()


def test_second_resume():
    gw = Gateway(lambda: 0)
    c = login(gw)
    assert resume(gw, seq=9).out[-1]['d'] is False
    assert c.session and c.session.alive and c.session.connection is c
    r = resume(gw)
    assert r.session and r.session.connection is r and r.session.alive
    assert c.open and not c.session and c.out[-1]['op'] == 9
    assert send(c, 1, 1)['op'] == 11
    assert send(r, 1, 2)['op'] == 11
    gw.dispatch('USER_UPDATE', p.user(1))
    assert r.out[-1]['t'] == 'USER_UPDATE' and c.out[-1]['op'] == 11
    gw.check('resume sequence')


def test_invalidated():
    now = 0
    gw = Gateway(lambda: now)
    c = login(gw)
    gw.dispatch('USER_UPDATE', p.user(1))
    c.signal(9, False)
    now = 5
    assert send(c, 2, dict(token='test', intents=0, properties=dict(browser='', os='', device='')))['t'] == 'READY'
    assert c.sent == {1}
    gw.check()


@pytest.mark.parametrize('initial', [False, True])
def test_outage(initial):
    gw = Gateway(lambda: 0, [p.unavailable_guild(1) if initial else p.guild(1)])
    c = login(gw, intents=1)
    if not initial:
        gw.delete(1, outage=True)
    assert c.out[-1]['t'] == 'GUILD_DELETE'
    before = len(c.out)
    send(c, 8, dict(guild_id=1, user_ids=[1]))
    assert len(c.out) == before
    gw.available(p.guild(1))
    assert c.out[-1]['d']['unavailable'] is False
    gw.delete(1, outage=False)
    gw.join(p.guild(1))
    assert 'unavailable' not in c.out[-1]['d']
    gw.check()


def test_nested_messages():
    gw = Gateway(lambda: 0)
    c = login(gw, intents=512)
    inner = p.message(2, author=p.user(2), content='quoted')
    for extra, visible in [({}, False), (dict(mentions=[p.user(1)]), True), (dict(author=p.user(1)), True)]:
        nested = dict(inner, **extra)
        gw.dispatch(
            'MESSAGE_CREATE',
            p.message(
                3,
                author=p.user(1),
                guild_id='1',
                content='visible',
                type=19,
                referenced_message=nested,
                message_reference=dict(guild_id='1', channel_id='1', message_id='2'),
            ),
        )
        event = c.out[-1]['d']
        assert event['content'] == 'visible'
        assert event['referenced_message']['content'] == ('quoted' if visible else '')
        gw.dispatch(
            'MESSAGE_CREATE',
            p.message(
                4,
                author=p.user(1),
                guild_id='1',
                message_reference=dict(type=1, channel_id='1', message_id='2'),
                message_snapshots=[dict(message=dict(content='quoted', mentions=nested['mentions']))],
            ),
        )
        event = c.out[-1]['d']
        assert event['message_snapshots'][0]['message']['content'] == ('quoted' if 'mentions' in extra else '')
        assert inner['content'] == 'quoted'
    gw.check()


def test_resume_negotiation():
    gw = Gateway(lambda: 0)
    login(gw, compress=True).close()
    assert resume(gw, gw.resume_url + '?compress=zlib-stream').session
    gw.check('resume compression')


def test_wrong_resume():
    valid = dict(token='test', session_id='1', seq=1)
    for key, value, diagnostic in [
        ('seq', 2, 'resume sequence'),
        ('seq', 1001, 'resume sequence'),
        ('seq', 0, 'resume sequence'),
        ('seq', -1, 'resume sequence'),
        ('seq', 1.5, 'resume fields'),
        ('seq', '1', 'resume fields'),
        ('seq', None, 'resume fields'),
        ('session_id', None, 'resume fields'),
        ('session_id', 'unknown', None),
        ('token', 'wrong', 'authentication'),
        ('seq', ..., 'resume fields'),
        ('session_id', ..., None),
    ]:
        gw = Gateway(lambda: 0)
        original = login(gw)
        original.close(1006)
        c = gw.connect(gw.resume_url)
        wrong = dict(valid)
        if value is ...:
            del wrong[key]
        else:
            wrong[key] = value
        c.out.clear()
        c.receive(json.dumps(dict(op=6, d=wrong)))
        assert c.open and not c.session
        assert c.out == ([] if 'session_id' not in wrong else [dict(op=9, d=False, t=None, s=None)])
        assert send(c, 6, valid)['t'] == 'RESUMED' and c.session is original.session
        gw.check(*([diagnostic] if diagnostic else []))


def test_retention():
    for now_after_close, works in [(20, True), (114, True), (115, False), (120, False)]:
        now = 0
        gw = Gateway(lambda: now)
        login(gw).close(1006)
        now = now_after_close
        gw.tick()
        assert bool(resume(gw).session) == works
        gw.check()


def test_confirmed():
    for beat in (False, True):
        gw = Gateway(lambda: 0)
        c = login(gw)
        for i in range(3):
            gw.dispatch('USER_UPDATE', p.user(i + 1))
        if beat:
            assert send(c, 1, 4)['op'] == 11
        c.close(1006)
        if beat:
            assert resume(gw, seq=3).out[-1] == dict(op=9, d=False, s=None, t=None)
        r = resume(gw, seq=4 if beat else 1)
        assert r.out[-1] == dict(op=0, t='RESUMED', s=5, d={})
        r.close(1006)
        assert resume(gw, seq=4).out[-1]['op'] == 9
        assert resume(gw, seq=5).out[-1]['s'] == 6
        gw.check()


def test_measured_close():
    now = 0
    gw = Gateway(lambda: now)
    c = login(gw)
    assert c.out[0]['d']['heartbeat_interval'] == 41250
    for now in (41.25, 60):
        gw.tick()
        assert c.open
    now = 60.6
    gw.tick()
    assert c.out[-1] == 1000
    assert resume(gw).session is c.session
    gw.check('heartbeat timeout')
    for raw, survives in [('bad', True), ('{}', True), ('{"op":3,"d":1}', False)]:
        gw = Gateway(lambda: 0)
        c = login(gw)
        c.receive(raw)
        assert c.out[-1] == 4002
        assert bool(resume(gw).session) == survives
        gw.check('decode' if survives else 'data')


def test_measured_login():
    for suffix, version in [('', 6), ('?v=99', 99)]:
        gw = Gateway(lambda: 0)
        c = gw.connect(gw.url + suffix)
        assert send(c, 2, dict(token='test', intents=0, properties=None))['op'] == 9
        ready = send(c, 2, dict(token='test', intents=0, properties=dict(browser='', os='', device='')))
        assert ready['d']['v'] == version
        assert send(c, 1, 1001)['op'] == 11
        c.close()
        assert resume(gw, gw.resume_url + suffix).session is c.session
        gw.check('heartbeat sequence')


def test_impossible():
    gw = Gateway(lambda: 0)
    login(gw).close()
    gw.dispatch('USER_UPDATE', p.user(2))
    assert resume(gw, seq=2).out[-1] == dict(op=9, d=False, s=None, t=None)
    gw.check('resume sequence')


def test_presence_fields():
    d = dict(activities=[dict(name='ok', type=0)], since=None, afk=False, status='online')
    c = login(Gateway(lambda: 0), presence=d)
    assert c.session and c.session.presence == d
    for k in ('afk', 'since', 'status'):
        assert send(login(Gateway(lambda: 0)), 3, {key: v for key, v in d.items() if k != key}) == 4002
    for a in [
        dict(type=0),
        dict(name='x', type=True),
        dict(name='x', type=1, url=1),
        dict(name='x', type=1, state=[]),
        dict(name='x', type=1, details=[]),
        dict(name='x', type=1, assets='x'),
        dict(name='x', type=1, flags=True),
        dict(name='x', type=1, buttons={}),
        dict(name='x', type=1, application_id=0),
        dict(name='x', type=1, unknown='x'),
    ]:
        assert send(login(Gateway(lambda: 0)), 3, dict(d, activities=[a])) == 4002


def test_extra_members():
    gw = Gateway(lambda: 0, [p.guild(1, members=[p.member(1)])])
    c = login(gw)
    data = send(c, 8, dict(guild_id=1, user_ids=['1', 1]))['d']
    assert data['members'] == [p.member(1)] and data['not_found'] == ['1']
    assert send(c, 8, dict(guild_id=1, query='Us', limit=0))['d']['members'] == [p.member(1)]
    assert send(c, 8, dict(guild_id=1, user_ids=[]))['d']['members'] == []
    c.out.clear()
    c.receive(json.dumps(dict(op=8, d=dict(guild_id=2, user_ids=[1]))))
    assert not c.out and c.open
    assert send(c, 8, dict(guild_id=1, user_ids=[3]))['d']['not_found'] == ['3']
    gw.check()


def test_thread_schema():
    gw = Gateway(lambda: 0, privileged=2)
    login(gw, intents=2)
    item = dict(id='1', user_id='1', flags=1, member=p.member(1), presence=None)
    body = dict(id='1', guild_id='2', member_count=5, added_members=[item])
    with pytest.raises(ValueError, match='join_timestamp'):
        gw.dispatch('THREAD_MEMBERS_UPDATE', body)
    item.update(join_timestamp='2026-01-01T00:00:00+00:00', presence={})
    with pytest.raises(ValueError, match='presence_update'):
        gw.dispatch('THREAD_MEMBERS_UPDATE', body)


def test_poll():
    for bit in (24, 25):
        gw = Gateway(lambda: 0, privileged=32768)
        c = login(gw, intents=(1 << bit) | 512 | 32768)
        gw.dispatch('MESSAGE_CREATE', p.message(2, guild_id='1', author=p.user(2), content='ok'))
        assert c.out[-1]['d']['content'] == 'ok'
        data = dict(channel_id='1', user_id='1', message_id='1', answer_id=1)
        for body in (data, dict(data, guild_id='1')):
            gw.dispatch('MESSAGE_POLL_VOTE_ADD', body)
        assert [m['d'] for m in c.out[3:]] == [dict(data, guild_id='1') if bit == 24 else data]
        gw.check()


def test_refused():
    for op in (31, 43):
        gw = Gateway(lambda: 0, [p.unavailable_guild(1)])
        assert send(login(gw), op, dict(guild_id=1, fields=42)) == 4001
        gw.check(f'opcode {op} not modelled')
    for d in (dict(guild_id=1), dict(guild_id=1, user_ids=[False]), dict(guild_id=1, query='', limit='0')):
        gw = Gateway(lambda: 0, [p.unavailable_guild(1)])
        assert send(login(gw), 8, d) == (4002 if len(d) == 1 else 4001)
    for d in (dict(self_mute='no', channel_id=2), dict(self_mute=False)):
        gw = Gateway(lambda: 0, [p.guild(1)], voice=lambda x: [])
        assert send(login(gw), 4, dict(d, guild_id=1, self_deaf=False)) == 4001
        gw.check('voice')
    for guild in (1, 2):
        gw = Gateway(lambda: 0, [p.guild(1)])
        c = login(gw)
        result = send(c, 4, dict(guild_id=guild, channel_id=2, self_deaf=False, self_mute=False))
        if guild == 2:
            assert c.open and result['t'] == 'READY'
            gw.check()
        else:
            assert result == 4001
            gw.check('voice placement not modelled')
    gw = Gateway(lambda: 0)
    assert send(gw.connect(first=None), 2, {}) == 4003
    gw.check('command before HELLO')


STAMP = '2024-01-01T00:00:00+00:00'
IN_GUILD = dict(guild_id='1')
REACTION = dict(channel_id='2', message_id='3', emoji=dict(id=None, name='x'))
RULE = dict(
    IN_GUILD,
    id='5',
    name='rule',
    creator_id='2',
    event_type=1,
    trigger_type=1,
    trigger_metadata={},
    actions=[dict(type=1)],
    enabled=True,
    exempt_roles=[],
    exempt_channels=['2'],
)
SOUND = dict(name='s', sound_id='5', volume=1.0, emoji_id=None, emoji_name='x', available=True)
SCHEDULED = dict(
    IN_GUILD,
    id='5',
    channel_id='2',
    name='event',
    scheduled_start_time=STAMP,
    scheduled_end_time=None,
    privacy_level=2,
    status=1,
    entity_type=2,
    entity_id=None,
    entity_metadata=None,
    recurrence_rule=None,
)
STAGE = dict(
    IN_GUILD,
    id='5',
    channel_id='2',
    topic='t',
    privacy_level=2,
    discoverable_disabled=False,
    guild_scheduled_event_id=None,
)
INTEGRATION = dict(IN_GUILD, id='5', name='i', type='discord', enabled=True, account=dict(id='5', name='i'))
ENTITLEMENT = dict(id='5', sku_id='6', application_id='1', type=8, deleted=False, starts_at=None, ends_at=STAMP)
SUBSCRIPTION = dict(
    id='5',
    user_id='2',
    sku_ids=['6'],
    entitlement_ids=[],
    renewal_sku_ids=None,
    current_period_start=STAMP,
    current_period_end=STAMP,
    status=0,
    canceled_at=None,
)
# Every dispatch under Receive Events that has no test of its own, with its required fields.
EVENTS = {
    'APPLICATION_COMMAND_PERMISSIONS_UPDATE': dict(IN_GUILD, id='5', application_id='1', permissions=[dict(id='2')]),
    'AUTO_MODERATION_RULE_CREATE': RULE,
    'AUTO_MODERATION_RULE_UPDATE': RULE,
    'AUTO_MODERATION_RULE_DELETE': RULE,
    'AUTO_MODERATION_ACTION_EXECUTION': dict(
        IN_GUILD,
        action=dict(type=1),
        rule_id='5',
        rule_trigger_type=1,
        user_id='2',
        content='bad word',
        matched_keyword='bad',
        matched_content='bad',
    ),
    'CHANNEL_INFO': dict(IN_GUILD, channels=[dict(id='2', status='s', voice_start_time=None)]),
    'VOICE_CHANNEL_STATUS_UPDATE': dict(IN_GUILD, id='2', status=None),
    'VOICE_CHANNEL_START_TIME_UPDATE': dict(IN_GUILD, id='2'),
    'THREAD_CREATE': p.thread(5, guild_id='1', newly_created=True, allow_extra=True),
    'THREAD_UPDATE': p.thread(5, guild_id='1'),
    'THREAD_DELETE': dict(IN_GUILD, id='5', parent_id='2', type=11),
    'THREAD_LIST_SYNC': dict(
        IN_GUILD, threads=[p.thread(5)], members=[dict(id='5', user_id='1', join_timestamp=STAMP, flags=0)]
    ),
    'THREAD_MEMBER_UPDATE': dict(IN_GUILD, join_timestamp=STAMP, flags=0),
    'CHANNEL_PINS_UPDATE': dict(channel_id='2'),
    'ENTITLEMENT_CREATE': ENTITLEMENT,
    'ENTITLEMENT_UPDATE': ENTITLEMENT,
    'ENTITLEMENT_DELETE': ENTITLEMENT,
    'GUILD_AUDIT_LOG_ENTRY_CREATE': dict(IN_GUILD, target_id=None, user_id='2', id='5', action_type=1),
    'GUILD_BAN_ADD': dict(IN_GUILD, user=p.user(2)),
    'GUILD_BAN_REMOVE': dict(IN_GUILD, user=p.user(2)),
    'GUILD_EMOJIS_UPDATE': dict(IN_GUILD, emojis=[dict(id='5', name='e')]),
    'GUILD_STICKERS_UPDATE': dict(IN_GUILD, stickers=[]),
    'GUILD_INTEGRATIONS_UPDATE': IN_GUILD,
    'GUILD_ROLE_CREATE': dict(IN_GUILD, role=p.role(5)),
    'GUILD_ROLE_UPDATE': dict(IN_GUILD, role=p.role(5)),
    'GUILD_ROLE_DELETE': dict(IN_GUILD, role_id='5'),
    'GUILD_SCHEDULED_EVENT_CREATE': SCHEDULED,
    'GUILD_SCHEDULED_EVENT_UPDATE': SCHEDULED,
    'GUILD_SCHEDULED_EVENT_DELETE': SCHEDULED,
    'GUILD_SCHEDULED_EVENT_USER_ADD': dict(IN_GUILD, guild_scheduled_event_id='5', user_id='2'),
    'GUILD_SCHEDULED_EVENT_USER_REMOVE': dict(IN_GUILD, guild_scheduled_event_id='5', user_id='2'),
    'GUILD_SOUNDBOARD_SOUND_CREATE': SOUND,
    'GUILD_SOUNDBOARD_SOUND_UPDATE': SOUND,
    'GUILD_SOUNDBOARD_SOUND_DELETE': dict(IN_GUILD, sound_id='5'),
    'GUILD_SOUNDBOARD_SOUNDS_UPDATE': dict(IN_GUILD, soundboard_sounds=[SOUND]),
    'SOUNDBOARD_SOUNDS': dict(IN_GUILD, soundboard_sounds=[SOUND]),
    'INTEGRATION_CREATE': INTEGRATION,
    'INTEGRATION_UPDATE': INTEGRATION,
    'INTEGRATION_DELETE': dict(IN_GUILD, id='5'),
    'INVITE_CREATE': dict(
        channel_id='2', code='c', created_at=STAMP, max_age=0, max_uses=0, temporary=False, uses=0, expires_at=None
    ),
    'INVITE_DELETE': dict(channel_id='2', code='c'),
    'MESSAGE_DELETE': dict(id='3', channel_id='2'),
    'MESSAGE_DELETE_BULK': dict(ids=['3'], channel_id='2'),
    'MESSAGE_REACTION_ADD': dict(REACTION, user_id='2', burst=False, type=0),
    'MESSAGE_REACTION_REMOVE': dict(REACTION, user_id='2', burst=False, type=0),
    'MESSAGE_REACTION_REMOVE_ALL': dict(channel_id='2', message_id='3'),
    'MESSAGE_REACTION_REMOVE_EMOJI': REACTION,
    'TYPING_START': dict(channel_id='2', user_id='2', timestamp=1),
    'VOICE_CHANNEL_EFFECT_SEND': dict(IN_GUILD, channel_id='2', user_id='2'),
    'WEBHOOKS_UPDATE': dict(IN_GUILD, channel_id='2'),
    'STAGE_INSTANCE_CREATE': STAGE,
    'STAGE_INSTANCE_UPDATE': STAGE,
    'STAGE_INSTANCE_DELETE': STAGE,
    'SUBSCRIPTION_CREATE': SUBSCRIPTION,
    'SUBSCRIPTION_UPDATE': SUBSCRIPTION,
    'SUBSCRIPTION_DELETE': SUBSCRIPTION,
}


@pytest.mark.parametrize('name', EVENTS)
def test_documented_events(name):
    gw = Gateway(lambda: 0, [p.guild(1)], privileged=PRIVILEGED)
    c = login(gw, intents=VALID)
    data = EVENTS[name]
    gw.dispatch(name, data)
    assert c.out[-1]['t'] == name and c.out[-1]['d'] == data
    if name not in ('THREAD_CREATE', 'THREAD_UPDATE'):  # They consist of the channel object, which has its own test.
        for key in data:
            with pytest.raises(ValueError, match=key):
                gw.dispatch(name, {k: v for k, v in data.items() if k != key})
    gw.check()


def test_event_routing():
    gw = Gateway(lambda: 0, [p.guild(1)], privileged=PRIVILEGED)
    c = login(gw, intents=1 << 11 | 1 << 20 | 1 << 21)
    count = len(c.out)
    typing = EVENTS['TYPING_START']
    for name in ('GUILD_ROLE_CREATE', 'MESSAGE_DELETE', 'MESSAGE_REACTION_ADD'):
        gw.dispatch(name, dict(EVENTS[name], guild_id='1'))
    gw.dispatch('TYPING_START', typing)  # Without a guild this needs the intent for direct messages.
    assert len(c.out) == count
    gw.dispatch('TYPING_START', dict(typing, guild_id='1', member=p.member(2)))
    assert c.out[-1]['t'] == 'TYPING_START'
    # Entitlements are in no intent, so everybody gets them.
    gw.dispatch('ENTITLEMENT_CREATE', ENTITLEMENT)
    assert c.out[-1]['t'] == 'ENTITLEMENT_CREATE'
    blocked = EVENTS['AUTO_MODERATION_ACTION_EXECUTION']
    gw.dispatch('AUTO_MODERATION_ACTION_EXECUTION', blocked)
    assert c.out[-1]['d'] == dict(blocked, content='', matched_content='')
    for name in ('RECONNECT', 'INVALID_SESSION', 'GUILD_ROLE_CREATED'):
        with pytest.raises(ValueError, match='Unknown payload kind'):
            gw.dispatch(name, {})
    gw.check()


def test_publish():
    members = [p.member(i, nick=f'nick{i}') for i in (1, 2, 3)]
    gw = Gateway(
        lambda: 0, [p.guild(5, channels=[p.channel(6)], threads=[p.thread(7)], members=members)], privileged=PRIVILEGED
    )
    c = login(gw, intents=VALID)

    def publish(name, data):
        gw.publish(name, data)
        assert c.out[-1]['t'] == name
        return c.out[-1]['d']

    partial = {k: v for k, v in members[1].items() if k not in ('user', 'pending')}
    store = MessageStore()
    store.listeners.append(gw.publish)
    first = store.write({'content': '<@3> <@4>'}, 0, '6', author=p.user(2))
    data = c.out[-1]['d']
    assert data['guild_id'] == '5' and data['member'] == partial and partial['nick'] == 'nick2'
    # User 4 is mentioned, but not a member.
    assert [(user['id'], user.get('member', {}).get('nick')) for user in data['mentions']] == [('3', 'nick3'), ('4', None)]
    store.write({'content': 'reply', 'message_reference': {'message_id': first['id']}}, 0, '6', author=p.user(1))
    assert c.out[-1]['d']['message_reference'] == dict(type=0, guild_id='5', channel_id='6', message_id=first['id'])
    assert 'guild_id' not in first and 'member' not in first
    store.write({'content': 'edited'}, 0, '6', previous=first)
    assert c.out[-1]['t'] == 'MESSAGE_UPDATE' and c.out[-1]['d']['guild_id'] == '5'
    store.delete(first)
    assert c.out[-1]['d'] == dict(id=first['id'], channel_id='6', guild_id='5')

    assert publish('MESSAGE_CREATE', p.message(9, channel_id='7'))['guild_id'] == '5'
    assert 'member' not in publish('MESSAGE_CREATE', p.message(9, channel_id='6', webhook_id='1'))
    assert publish('MESSAGE_CREATE', p.message(9, channel_id='6', tts=True))['tts'] is True
    assert publish('MESSAGE_UPDATE', p.message(9, channel_id='6', tts=True))['tts'] is False
    for name, message in (
        ('MESSAGE_CREATE', p.message(9, channel_id='8')),
        ('MESSAGE_DELETE', dict(id='9', channel_id='8')),
    ):
        assert publish(name, message) == message  # a DM
    gw.check()


def test_refused_resume_only():
    gw = Gateway(lambda: 0)
    login(gw).close(4000, client=True)
    for op, expected in ((6, [4000]), (2, [])):
        gw.now = lambda: 5
        c = gw.connect()
        c.login = lambda op, d: 4000 if op == 6 and d['session_id'] == '1' else None
        data = dict(session_id='1', seq=1) if op == 6 else dict(properties=dict(os='', browser='', device=''), intents=0)
        c.receive(json.dumps(dict(op=op, d=dict(data, token='test'))))
        assert [item for item in c.out if type(item) is int] == expected and c.open == (op == 2)
    assert len(gw.sessions) == 2
    gw.check()


def test_ended_session_stays_ended():
    gw = Gateway(lambda: 0)
    first = login(gw)
    gw.sessions['1'].alive = False
    first.close(4000, client=True)
    assert send(gw.connect(), 6, dict(token='test', session_id='1', seq=1)) == dict(op=9, d=False, s=None, t=None)
    gw.check()


@pytest.mark.parametrize('code, survives', [(9, True), (4000, True), (4007, False), (4009, False), (4014, False)])
def test_refused_login(code, survives):
    gw = Gateway(lambda: 0)
    old = login(gw)
    old.close(4000, client=True)
    session = gw.sessions['1']
    for op, data in ((2, dict(token='test')), (6, dict(token='test', session_id='1', seq=1))):
        c = gw.connect()
        c.login = code
        answer = send(c, op, data)
        assert answer == dict(op=9, d=False, s=None, t=None) if code == 9 else answer == code
        assert c.open == (code == 9) and c.session is None
        assert session.alive == (survives or op == 2)
    assert len(gw.sessions) == 1 and gw.limit()['remaining'] == 999
    gw.check()


@pytest.mark.parametrize('scripted', [False, True])
def test_measured_daily_limit(scripted):
    """On the real Discord 4013 used up a login, and 4010 none (6 of 6 each)."""
    gw = Gateway(lambda: 0)
    for code, options, remaining in ((4010, dict(shard=[1, 1]), 1000), (4013, dict(intents=1 << 17), 999)):
        c = gw.connect()
        if scripted:
            c.login, options = code, {}
        data = dict(token='test', intents=0, properties=dict(os='', browser='', device=''))
        assert send(c, 2, dict(data, **options)) == code
        assert gw.limit()['remaining'] == remaining
    c = gw.connect()
    c.login = 4013
    assert send(c, 6, dict(token='test', session_id='1', seq=1)) == 4013
    assert gw.limit()['remaining'] == 999  # RESUME isn't a login.
