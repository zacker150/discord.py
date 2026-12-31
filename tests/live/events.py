"""What the program looks at in the messages between a bot and Discord. Everything else is neither kept nor written."""

from __future__ import annotations

from typing import Any, Collection, Dict, Mapping, Optional

from record import Privacy

GATEWAY_OPS = {
    1: 'heartbeat',
    2: 'IDENTIFY',
    4: 'voice state',
    6: 'RESUME',
    7: 'RECONNECT',
    8: 'request members',
    9: 'INVALID_SESSION',
    10: 'HELLO',
    11: 'heartbeat ack',
}
VOICE_OPS = {
    0: 'IDENTIFY',
    1: 'select protocol',
    2: 'READY',
    3: 'heartbeat',
    4: 'session description',
    5: 'speaking',
    6: 'heartbeat ack',
    7: 'RESUME',
    8: 'HELLO',
    9: 'RESUMED',
    11: 'clients connect',
    13: 'client disconnect',
    21: 'prepare transition',
    22: 'execute transition',
    23: 'transition ready',
    24: 'prepare epoch',
    25: 'external sender',
    26: 'key package',
    27: 'proposals',
    28: 'commit and welcome',
    29: 'announce commit',
    30: 'welcome',
    31: 'invalid commit or welcome',
}
FRAMES = {25, 26, 27, 28, 29, 30}  # the binary ones


class Watch:
    """Picks the messages that concern the two bots in the test server.

    `bots` maps the user IDs of the bots to their names, and `channels` holds the IDs of the program's channels.
    """

    def __init__(self, privacy: Privacy, server: int, bots: Mapping[str, str], channels: Collection[str]) -> None:
        self.privacy = privacy
        self.server = str(server)
        self.bots = bots
        self.channels = channels

    def gateway(self, payload: Dict[str, Any], way: str) -> Optional[Dict[str, Any]]:
        op, data = payload.get('op'), payload.get('d')
        if op != 0:
            return self._command(op, data) if way == 'up' else self._control(op, data)
        event = payload.get('t') or ''
        data = data or {}
        if event == 'READY':
            self.privacy.secret(data.get('session_id'), '<session>')
            return {'servers': len(data.get('guilds', ())), 'shard': data.get('shard')}
        if event == 'RESUMED':
            return {}
        if event == 'RATE_LIMITED':
            return {'opcode': data.get('opcode'), 'retry_after': data.get('retry_after')}
        if str(data.get('id') if event.startswith('GUILD_CREATE') else data.get('guild_id')) != self.server:
            return None
        if event == 'GUILD_CREATE':
            return {'members': len(data.get('members', ())), 'member_count': data.get('member_count')}
        if event == 'GUILD_MEMBERS_CHUNK':
            return {
                'members': len(data.get('members', ())),
                'chunk_index': data.get('chunk_index'),
                'chunk_count': data.get('chunk_count'),
            }
        if event == 'VOICE_STATE_UPDATE':
            self.privacy.secret(data.get('session_id'), '<session>')
            return {'user': data['user_id'], 'channel': data.get('channel_id')} if data['user_id'] in self.bots else None
        if event == 'VOICE_SERVER_UPDATE':
            self.privacy.secret(data.get('token'), '<token>')
            endpoint = data.get('endpoint')
            if endpoint:
                self.voice_server(endpoint)
            return {'endpoint': endpoint}
        if event == 'INTERACTION_CREATE':
            self.privacy.secret(data.get('token'), '<token>')
            inner = data.get('data') or {}
            return {
                'interaction_id': data.get('id'),
                'type': data.get('type'),
                'which': inner.get('custom_id') or inner.get('name'),
            }
        if event.startswith('MESSAGE_') and data.get('channel_id') in self.channels:
            author = (data.get('author') or {}).get('id')
            if author is not None and author not in self.bots and 'webhook_id' not in data:
                return None  # somebody else
            info = {'channel': data['channel_id'], 'message': data.get('id') or data.get('message_id'), 'user': author}
            if author in self.bots:
                info['content'] = data.get('content')
                info['timestamp'] = data.get('timestamp')
                info['interaction'] = 'interaction' in data
                info['interaction_metadata'] = 'interaction_metadata' in data
            return info
        return None

    def voice_server(self, endpoint: str) -> None:
        host = endpoint.partition('://')[2] or endpoint
        host = host.partition(':')[0]
        if not host.startswith('127.') and self.privacy.short(host).startswith('id-'):
            self.privacy.name(host, f'voice-server-{self.privacy.names("voice-server-") + 1}')

    def _command(self, op: Any, data: Any) -> Dict[str, Any]:
        if op == 2:
            return {'shard': data.get('shard')}
        if op == 4:
            return {'channel': data.get('channel_id')}
        if op == 6:
            return {'seq': data.get('seq'), 'session': data.get('session_id') is not None}
        if op == 8:
            return {'user_ids': len(data.get('user_ids') or ())}
        return {}

    def _control(self, op: Any, data: Any) -> Dict[str, Any]:
        if op == 9:
            return {'resumable': data}
        return {'interval': data.get('heartbeat_interval')} if op == 10 else {}

    def voice(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """The secret key is in one of these messages, so only what is named here is taken."""
        op, data = payload.get('op'), payload.get('d')
        if not isinstance(data, dict):
            return {}
        if op in (0, 7):
            self.privacy.secret(data.get('token'), '<token>')
        info = {key: data[key] for key in ('transition_id', 'epoch', 'protocol_version', 'mode') if key in data}
        if 'dave_protocol_version' in data:
            info['protocol_version'] = data['dave_protocol_version']
        users = data.get('user_ids') or ([data['user_id']] if 'user_id' in data else [])
        if users:
            info['users'] = [self.bots.get(str(user), 'somebody else') for user in users]
        return info
