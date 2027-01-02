# -*- coding: utf-8 -*-

"""

Tests for the DAVE E2EE plumbing on the voice websocket, with a stand-in for davey that fails on request

test_voice_dave_call.py has those of whole calls.

"""

import asyncio
import inspect
import struct
import threading
import types
from unittest.mock import Mock

import pytest

from discord.gateway import DiscordVoiceWebSocket
from discord.voice_state import ConnectionFlowState, VoiceConnectionState


def binary_frame(seq: int, op: int, payload: bytes) -> bytes:
    return struct.pack('>H', seq) + bytes([op]) + payload


def test_voice_connection_state_accepts_binary_hook():
    # The voice-recv extension feature-detects the fork with exactly this check.
    assert 'binary_hook' in inspect.signature(VoiceConnectionState.__init__).parameters


def test_voice_opcodes():
    assert DiscordVoiceWebSocket.CLIENTS_CONNECT == 11
    assert DiscordVoiceWebSocket.CLIENT_CONNECT == 12
    assert DiscordVoiceWebSocket.CLIENT_DISCONNECT == 13
    assert DiscordVoiceWebSocket.MEDIA_SINK_WANTS == 15
    assert DiscordVoiceWebSocket.FLAGS == 18
    assert DiscordVoiceWebSocket.PLATFORM == 20


# --- A2: received_message restructure -------------------------------------


class OldDaveSession:
    """Records what the handshake asks of davey, before 0.2.0."""

    instances = []

    def __init__(self, protocol_version, user_id, channel_id):
        self.protocol_version = protocol_version
        self.user_id = user_id
        self.channel_id = channel_id
        self.ready = True
        self.epoch = 1
        self.status = 'active'
        self.voice_privacy_code = 'test-privacy-code'
        self.passthrough_calls = []
        self.reinit_calls = []
        self.reset_calls = 0
        self.transitions = []
        ScriptedDaveSession.instances.append(self)

    def reinit(self, protocol_version, user_id, channel_id):
        self.protocol_version = protocol_version
        self.reinit_calls.append((protocol_version, user_id, channel_id))

    def reset(self):
        self.reset_calls += 1

    def set_passthrough_mode(self, enabled, duration):
        self.passthrough_calls.append((enabled, duration))

    def get_serialized_key_package(self):
        return b'key-package'


class ScriptedDaveSession(OldDaveSession):
    """What davey 0.2.0 added: it takes keys into use only when it's told to."""

    @property
    def can_encrypt(self):
        return self.ready

    def prepare_transition(self, transition_id, protocol_version):
        self.transitions.append(('prepare', transition_id, protocol_version))

    def execute_transition(self, transition_id):
        self.transitions.append(('execute', transition_id))


class RecordingVoiceClient:
    def __init__(self):
        self.channel = None
        self.ws = None
        self.user = StubUser()
        self.supported_modes = ('aead_xchacha20_poly1305_rtpsize',)
        self.dave_events = []

    def _dave_state_changed(self, reason):
        self.dave_events.append(('state', reason))

    def on_dave_transition_prepared(self, transition_id, protocol_version):
        self.dave_events.append(('prepared', transition_id, protocol_version))

    def on_dave_transition_executed(self, transition_id, protocol_version):
        self.dave_events.append(('executed', transition_id, protocol_version))

    def on_dave_epoch_prepared(self, epoch, protocol_version):
        self.dave_events.append(('epoch', epoch, protocol_version))


class StubChannel:
    def __init__(self, channel_id=999, voice_states=None):
        self.id = channel_id
        self.voice_states = voice_states or {}


class StubUser:
    def __init__(self, user_id=42):
        self.id = user_id


@pytest.fixture
def harness(monkeypatch):
    """A real VoiceConnectionState and websocket wired to stubs."""
    import discord.voice_state as voice_state

    ScriptedDaveSession.instances = []
    # Substitute the whole module rather than patching the real one, so these
    # tests run whether or not davey is installed.
    monkeypatch.setattr(voice_state, 'davey', types.SimpleNamespace(DaveSession=ScriptedDaveSession), raising=False)
    monkeypatch.setattr(voice_state, 'has_dave', True)

    voice_client = RecordingVoiceClient()
    voice_client.channel = StubChannel()

    state = VoiceConnectionState.__new__(VoiceConnectionState)
    state.voice_client = voice_client  # type: ignore
    state.dave_lock = threading.RLock()
    state.dave_session_generation = 0
    state.dave_session = None
    state.dave_protocol_version = 0
    state.dave_pending_transitions = {}
    state.dave_downgraded = False
    state.dave_known_user_ids = set()
    state.dave_external_sender = None
    state._state = ConnectionFlowState.connected
    state._moves = {}

    ws = DiscordVoiceWebSocket(None, None)  # type: ignore
    ws._connection = state  # type: ignore
    voice_client.ws = ws
    state.ws = ws

    sent_json = []
    sent_binary = []

    async def send_as_json(payload):
        sent_json.append(payload)

    async def send_binary(opcode, payload):
        sent_binary.append((opcode, payload))

    ws.send_as_json = send_as_json  # type: ignore
    ws.send_binary = send_binary  # type: ignore

    return state, ws, sent_json, sent_binary, voice_client


def frame(op, data):
    return {'op': op, 'd': data}


@pytest.mark.asyncio
async def test_dave_handler_error_does_not_escape_and_rekeys(harness):
    # G2: a davey failure must not kill the poller.
    state, ws, sent_json, sent_binary, vc = harness
    state.dave_protocol_version = 1
    session = ScriptedDaveSession(1, 42, 999)
    state.dave_session = session

    def boom(enabled, duration):
        raise ValueError('davey exploded')

    session.set_passthrough_mode = boom

    await ws.received_message(
        frame(DiscordVoiceWebSocket.DAVE_PREPARE_TRANSITION, {'transition_id': 4, 'protocol_version': 0})
    )

    assert sent_json == [{'op': DiscordVoiceWebSocket.MLS_INVALID_COMMIT_WELCOME, 'd': {'transition_id': 4}}]


@pytest.mark.asyncio
async def test_membership_tracking_survives_unexpected_payload(harness):
    state, ws, sent_json, sent_binary, vc = harness

    await ws.received_message(frame(DiscordVoiceWebSocket.CLIENT_DISCONNECT, {}))

    assert state.dave_known_user_ids == set()


# --- A3: binary handlers --------------------------------------------------


@pytest.fixture
def binary_harness(harness, monkeypatch):
    """Provide controllable MLS operations and the real recovery path."""
    import discord.gateway as gateway

    state, ws, sent_json, sent_binary, vc = harness
    session = ScriptedDaveSession(1, 42, 999)
    session.set_external_sender = Mock()
    session.process_proposals = Mock(return_value=None)
    session.process_commit = Mock()
    session.process_welcome = Mock()
    state.dave_session = session
    state.dave_protocol_version = 1
    monkeypatch.setattr(
        gateway,
        'davey',
        types.SimpleNamespace(
            ProposalsOperationType=types.SimpleNamespace(append=0, revoke=1),
            CommitWelcome=types.SimpleNamespace,
            SessionStatus=types.SimpleNamespace(inactive='inactive', pending='pending'),
        ),
        raising=False,
    )
    return harness, session


@pytest.mark.asyncio
@pytest.mark.parametrize('members, expected', [({11, 10}, [10, 11, 42]), (set(), None)])
@pytest.mark.parametrize('operation', [0, 1])
@pytest.mark.parametrize('welcome', [b'welcome', None])
async def test_proposals_validate_members_and_send_commit(binary_harness, members, expected, operation, welcome):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    state.dave_known_user_ids = members
    session.process_proposals.return_value = types.SimpleNamespace(commit=b'commit', welcome=welcome)

    await ws.received_binary_message(binary_frame(1, ws.MLS_PROPOSALS, bytes([operation]) + b'proposals'))

    session.process_proposals.assert_called_once_with(operation, b'proposals', expected_user_ids=expected)
    assert sent_binary == [(ws.MLS_COMMIT_WELCOME, b'commit' + (welcome or b''))]
    assert sent_json == []


@pytest.mark.asyncio
async def test_proposal_without_commit_sends_nothing(binary_harness):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    await ws.received_binary_message(binary_frame(1, ws.MLS_PROPOSALS, b'\x00proposals'))
    assert sent_binary == []


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [b'\x00bad', b'', b'\x02invalid'])
async def test_invalid_proposals_rekey_before_hooks(binary_harness, payload):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    session.process_proposals.side_effect = ValueError('unknown member')
    observed = []

    async def hook(*args):
        observed.append(list(sent_binary))

    ws._binary_hook = hook
    await ws.received_binary_message(binary_frame(2, ws.MLS_PROPOSALS, payload))

    assert sent_binary == [(ws.MLS_KEY_PACKAGE, b'key-package')]
    assert observed == [sent_binary]
    assert sent_json == []
    assert session.reinit_calls == [(1, 42, 999)]
    assert vc.dave_events == [('state', 'binary_op_27')]


@pytest.mark.asyncio
async def test_davey_that_changes_keys_by_itself(harness):
    # davey before 0.2.0 has neither the transitions nor `can_encrypt`.
    state, ws, sent_json, sent_binary, vc = harness
    state.dave_protocol_version = 1
    state.dave_session = OldDaveSession(1, 42, 999)
    assert state.can_encrypt
    await ws.received_message(frame(ws.DAVE_PREPARE_TRANSITION, {'transition_id': 3, 'protocol_version': 0}))
    await ws.received_message(frame(ws.DAVE_EXECUTE_TRANSITION, {'transition_id': 3}))
    assert state.dave_protocol_version == 0
    assert vc.dave_events == [('prepared', 3, 0), ('executed', 3, 0)]


def test_ready_session_without_a_key_cannot_encrypt(harness, monkeypatch):
    # davey 0.2.0 and later, when everybody else has left.
    state, *_ = harness
    state.dave_protocol_version = 1
    state.dave_session = ScriptedDaveSession(1, 42, 999)
    assert state.can_encrypt
    monkeypatch.setattr(ScriptedDaveSession, 'can_encrypt', False)
    assert state.dave_session.ready
    assert not state.can_encrypt


@pytest.mark.asyncio
@pytest.mark.parametrize('op, method', [(29, 'process_commit'), (30, 'process_welcome')])
async def test_binary_transition_ack_failure_preserves_session(binary_harness, op, method, caplog):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    observed = []

    async def fail_ack(transition_id):
        raise ConnectionError('ack transport failure')

    async def hook(ws, opcode, seq, payload):
        observed.append((opcode, seq))

    ws.send_transition_ready = fail_ack
    ws._binary_hook = hook
    await ws.received_binary_message(binary_frame(3, op, struct.pack('>H', 7) + b'body'))

    getattr(session, method).assert_called_once_with(b'body')
    assert state.dave_pending_transitions == {7: 1}
    assert session.reinit_calls == []
    assert session.reset_calls == 0
    assert sent_json == []
    assert sent_binary == []
    assert observed == [(op, 3)]
    assert vc.dave_events == [('state', f'binary_op_{op}')]
    assert 'ack transport failure' in caplog.text

    # The server may have received the ack before the transport reported failure.
    # Its execute frame must still apply to the session that accepted the commit.
    await ws.received_message(frame(ws.DAVE_EXECUTE_TRANSITION, {'transition_id': 7}))
    assert state.dave_pending_transitions == {}
    assert state.dave_protocol_version == 1
    assert session.reinit_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('op, method', [(29, 'process_commit'), (30, 'process_welcome')])
@pytest.mark.parametrize('payload, transition_id', [(b'', 0), (b'\x01', 0), (b'\x00\x07bad', 7)])
async def test_invalid_binary_transition_recovers(binary_harness, op, method, payload, transition_id):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    getattr(session, method).side_effect = ValueError('invalid MLS data')
    await ws.received_binary_message(binary_frame(4, op, payload))
    assert sent_json == [{'op': ws.MLS_INVALID_COMMIT_WELCOME, 'd': {'transition_id': transition_id}}]
    assert sent_binary == [(ws.MLS_KEY_PACKAGE, b'key-package')]
    assert state.dave_pending_transitions == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['sender', 'proposal', 'recovery', 'send', 'hook', 'callback'])
async def test_binary_failures_do_not_prevent_next_frame(binary_harness, failure, caplog):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    observed = []

    async def hook(ws, op, seq, payload):
        observed.append(('hook', seq))
        if failure == 'hook':
            raise RuntimeError('hook failed')

    def changed(reason):
        observed.append(('state', reason))
        if failure == 'callback':
            raise RuntimeError('callback failed')

    ws._binary_hook = hook
    vc._dave_state_changed = changed
    op, payload = ws.MLS_EXTERNAL_SENDER, b'sender'
    if failure == 'sender':
        session.set_external_sender.side_effect = RuntimeError('sender failed')
    elif failure == 'proposal':
        op, payload = ws.MLS_PROPOSALS, b'\x00proposals'
        session.process_proposals.side_effect = RuntimeError('proposal failed')
    elif failure == 'recovery':
        op, payload = ws.MLS_WELCOME, b'\x00\x07bad'
        session.process_welcome.side_effect = ValueError('bad welcome')

        async def recover(transition_id):
            raise RuntimeError('recovery failed')

        state._recover_from_invalid_commit = recover
    elif failure == 'send':
        op, payload = ws.MLS_PROPOSALS, b'\x00proposals'
        session.process_proposals.return_value = types.SimpleNamespace(commit=b'commit', welcome=None)

        async def send(*args):
            raise RuntimeError('send failed')

        ws.send_binary = send

    await ws.received_binary_message(binary_frame(5, op, payload))
    await ws.received_binary_message(binary_frame(6, 99, b'next'))

    assert observed == [('hook', 5), ('state', f'binary_op_{op}'), ('hook', 6), ('state', 'binary_op_99')]
    assert ws.seq_ack == 6
    assert 'Failed' in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [b'', b'\x00', b'\x00\x01'])
async def test_truncated_binary_header_preserves_sequence(binary_harness, payload):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    ws.seq_ack = 10
    await ws.received_binary_message(payload)
    assert ws.seq_ack == 10
    assert vc.dave_events == []


@pytest.mark.asyncio
async def test_binary_cancellation_propagates(binary_harness):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    session.set_external_sender.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await ws.received_binary_message(binary_frame(1, ws.MLS_EXTERNAL_SENDER, b'sender'))


@pytest.mark.asyncio
async def test_proposal_rekey_failure_still_notifies(binary_harness):
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    session.process_proposals.side_effect = ValueError('invalid proposal')

    async def reinit():
        raise RuntimeError('cannot re-key')

    state.reinit_dave_session = reinit
    await ws.received_binary_message(binary_frame(1, ws.MLS_PROPOSALS, b'\x00bad'))
    assert vc.dave_events == [('state', 'binary_op_27')]


@pytest.mark.parametrize('expected_user_ids', [None, [10, 42]])
def test_real_davey_accepts_expected_user_ids(expected_user_ids):
    """Check the native binding accepts the keyword and rejects invalid MLS bytes."""
    davey = pytest.importorskip('davey')
    session = davey.DaveSession(1, 42, 999)
    with pytest.raises(ValueError):
        session.process_proposals(davey.ProposalsOperationType.append, b'invalid', expected_user_ids=expected_user_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize('op, method', [(29, 'process_commit'), (30, 'process_welcome')])
@pytest.mark.parametrize('fails', [False, True])
async def test_binary_hook_observes_mls_duration_and_next_frame_clears_it(binary_harness, monkeypatch, op, method, fails):
    import discord.gateway as gateway
    harness, session = binary_harness
    state, ws, sent_json, sent_binary, vc = harness
    if fails:
        getattr(session, method).side_effect = ValueError('invalid MLS')
    ticks = iter([100.0, 100.025])
    monkeypatch.setattr(gateway.time, 'perf_counter', lambda: next(ticks))
    durations = []
    async def hook(*args):
        durations.append(ws.dave_mls_processing_ms)
    ws._binary_hook = hook
    await ws.received_binary_message(binary_frame(1, op, struct.pack('>H', 7) + b'body'))
    await ws.received_binary_message(binary_frame(2, 99, b'other'))
    assert durations[0] == pytest.approx(25.0)
    assert durations[1] is None
    await ws.received_binary_message(b'')
    assert ws.dave_mls_processing_ms is None
