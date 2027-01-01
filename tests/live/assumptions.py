"""What is known about Discord, and which TLA+ models it matters for. The table in README.md is made from this:
`python assumptions.py`.
"""

from __future__ import annotations

from typing import Dict, List, NamedTuple


class Assumption(NamedTuple):
    text: str
    models: str
    scenarios: str = ''  # that check it
    why_not: str = ''  # it isn't checked, or not completely


ASSUMPTIONS: Dict[str, Assumption] = {
    # The gateway
    'resume-at-default': Assumption(
        'Discord accepts a RESUME at the default gateway, so a session can go on when its resume URL is dead.',
        'gateway-client, shard-supervisor',
        'gateway.resume-at-default',
    ),
    'replay-before-resumed': Assumption(
        'Discord replays the missed events, then sends RESUMED.', 'ready-chunking', 'gateway.resume'
    ),
    'normal-close-ends-session': Assumption(
        'Close codes 1000 and 1001 from the client end the session. After 4000 or a lost connection it goes on.',
        'gateway-client',
        'gateway.sessions',
    ),
    'gone-session-invalidated': Assumption(
        'Discord answers a RESUME of a session that is gone with INVALID_SESSION.', 'gateway-client', 'gateway.sessions'
    ),
    'bad-sequence': Assumption(
        'Discord answers a RESUME with a sequence number that is too high with INVALID_SESSION, not with close code 4007. The '
        'session can still be resumed with the right number.',
        'gateway-client',
        'gateway.sessions',
    ),
    'timed-out-4009': Assumption(
        'After close code 4009 Discord wants a new session. The documentation says that the session timed out then.',
        'gateway-client, shard-supervisor',
        'gateway.close-codes',
        "Only the library's side, with a 4009 from the proxy. An old session gets INVALID_SESSION, and nothing is known that "
        'makes Discord send 4009.',
    ),
    'null-session': Assumption(
        'Discord answers a RESUME whose session ID is null with INVALID_SESSION, not with close code 4002.',
        'gateway-client, shard-supervisor',
        'gateway.sessions',
    ),
    'payload-compression': Assumption(
        'Discord compresses payloads after an IDENTIFY with `compress: true` if the URL asks for no compression.',
        'gateway-client',
        'gateway.sessions',
    ),
    'resume-elsewhere': Assumption(
        'Resuming elsewhere than at the resume URL leads to more disconnects.',
        'gateway-client',
        why_not='Discord documents it without a number. It would take days with many sessions to measure.',
    ),
    'send-limit': Assumption(
        'Discord closes a connection that sends more than 120 messages in 60 s.',
        'gateway-client, gateway-limiter',
        why_not='Checking it means breaking the limit on purpose. Tried once with 219 voice state updates: the connection was '
        "still open 5 s later. Whether these count isn't known.",
    ),
    'identify-spacing': Assumption(
        'A bot may IDENTIFY once in 5 s (`max_concurrency` is 1), so the shards of one bot start one after the other.',
        'shard-supervisor',
        'shards.drops',
    ),
    # Members
    'chunk-answer': Assumption(
        'Discord answers a request for all members with chunks that arrive in order on one connection.',
        'ready-chunking',
        'members.chunking',
        'The order only shows in a server with more than 1000 members.',
    ),
    'chunk-limit': Assumption(
        'Discord allows one request for all members per server in 30 s. It answers another one with RATE_LIMITED.',
        'ready-chunking',
        'members.chunking',
    ),
    'chunk-lost': Assumption(
        'A request for members can get lost if the connection breaks before the answer. Nobody has observed it.',
        'ready-chunking',
        'members.lost-request',
        "One try per run. That it wasn't lost once doesn't show that it can't be.",
    ),
    'chunk-older-than-event': Assumption(
        'A chunk may be older than an event that came before it.',
        'ready-chunking',
        why_not="Somebody would have to join or change in the same moment, and two bots can't do that.",
    ),
    # Voice
    'voice-event-order': Assumption(
        'The state event of a join or a move came before the server event whenever it was measured. Discord promises no order, so '
        'both have to work.',
        'voice-client-api, dave-session',
        'voice.moves, voice.events',
        'The order is written down each time and not compared. voice.reordered makes both orders happen.',
    ),
    'voice-events-in-order': Assumption(
        "State events arrive in the order in which things happened, and so do server events. A leave doesn't overtake them.",
        'voice-client-api',
        'voice.events',
    ),
    'voice-move-both': Assumption(
        'A move to another channel brings one state event and one server event. Two moves in a row can bring a single server '
        'event.',
        'voice-client-api',
        'voice.moves',
        'Two moves in a row are only written down, because it depends on the timing.',
    ),
    'voice-same-channel': Assumption(
        'Joining the channel the bot is in already brings a state event but no server event.',
        'voice-client-api',
        'voice.events',
    ),
    'voice-leave-twice': Assumption(
        "Leaving when the bot isn't in voice brings nothing.", 'voice-client-api', 'voice.events'
    ),
    'voice-old-socket': Assumption(
        'After a move Discord closes the old voice websocket: with 4014 if somebody stays in the old channel, else with 4022.',
        'voice-client-api',
        'voice.moves',
        '4014 is compared. The other codes are only written down, because it depends on the timing which of them come.',
    ),
    'voice-no-endpoint': Assumption(
        'A server event can come without an endpoint, and another one follows.',
        'voice-client-api',
        why_not="It happens when a voice server fails. A bot can't cause that.",
    ),
    'voice-discovery': Assumption(
        'If the bot keeps asking, an answer to IP discovery gets through.', 'socket-reader', 'voice.play'
    ),
    # Encrypted calls
    'dave-text': Assumption(
        'The voice server follows the protocol text: a change is announced, both sides get ready, then it is executed.',
        'dave-session',
        'dave.rejoin',
    ),
    'dave-sender': Assumption(
        'The external sender is the same for a whole voice connection. It may come before the session description.',
        'dave-session',
        'dave.rejoin',
    ),
    'dave-readd': Assumption(
        'The server adds a client again when it sends a new key package.', 'dave-session', 'dave.rejoin'
    ),
    'dave-proposals': Assumption(
        'Proposals go only to clients that the server counts as members, or to all before the first group exists.',
        'dave-session',
        'dave.rejoin',
    ),
    'dave-old-key-package': Assumption(
        "After it announced a new group, the server doesn't use a key package from before.",
        'dave-session',
        why_not="The server doesn't say which key package it used, and only an upgrade in mid-call would show it.",
    ),
    'dave-crossing-adds': Assumption(
        'What the server does with a key package that arrives while an earlier one is committed: revoke or finish the old one.',
        'dave-session',
        why_not="It takes two key packages within one round trip, with a commit between them. That can't be timed from outside.",
    ),
    'dave-late-state': Assumption(
        'When the state event of a move is late, the server tries to add the client at most twice before it arrives.',
        'dave-session',
        why_not="The server's delays can't be controlled from outside.",
    ),
    'dave-downgrade': Assumption(
        'A call is downgraded with a numbered transition, and upgraded with a new epoch and another one.',
        'dave-session',
        why_not='It needs a client without DAVE in the call. The library always offers DAVE.',
    ),
    # HTTP
    'http-steps-left': Assumption(
        'Sending messages and all requests with the token of a webhook have a limit that comes back one request at a time: every '
        '1 s and 0.4 s. `X-RateLimit-Remaining` is the number of these steps that fit into the limit besides '
        '`X-RateLimit-Reset-After`.',
        'http-ratelimit, webhook-ratelimit',
        'http.burst, webhooks.burst',
        'Other routes have windows with a fixed end. None of them is compared.',
    ),
    'http-steps-end': Assumption(
        'In such a bucket `X-RateLimit-Reset` is the time when all requests are free. Each accepted request moves it on by one '
        'step, so the replies to a burst name different ends.',
        'http-ratelimit, webhook-ratelimit',
        'http.burst, webhooks.burst',
    ),
    'http-clock': Assumption(
        "`X-RateLimit-Reset` minus `X-RateLimit-Reset-After` is Discord's time when it answered.",
        'http-ratelimit',
        'http.burst, http.shared-bucket',
    ),
    'http-both-headers': Assumption(
        'A reply with `X-RateLimit-Remaining` always has `X-RateLimit-Reset-After` too, as a finite number.',
        'http-ratelimit, webhook-ratelimit',
        'http.burst, http.shared-bucket, webhooks.burst',
    ),
    'http-shared-bucket': Assumption(
        'Different routes can share a bucket. Each channel has its own.', 'http-ratelimit', 'http.shared-bucket'
    ),
    'http-429-body': Assumption(
        'A 429 from Discord has a `Via` header and a JSON body with a finite `retry_after`, which can be shorter than the header '
        '`Retry-After`.',
        'http-ratelimit, webhook-ratelimit',
        'http.burst, http.shared-bucket, webhooks.burst',
        'Only the headers, and only if a 429 comes. None is caused on purpose.',
    ),
    'http-global': Assumption(
        'A bot has a global limit, and a 429 says if it was that one.',
        'http-ratelimit',
        why_not='Reaching it takes a flood of requests.',
    ),
    'http-reset': Assumption(
        'A connection can break after Discord handled the request.',
        'http-ratelimit, webhook-ratelimit, interaction-response',
        why_not="HTTP doesn't go through the proxy, so nothing can break it at the right moment.",
    ),
    # Messages and interactions
    'message-order': Assumption(
        'Messages that are sent at the same moment can arrive in another order than their times, also two of one author. '
        '[#31](https://github.com/zacker150/discord.py/pull/31) keeps a cooldown right then.',
        'command-concurrency',
        'http.burst, messages.commands',
        'How many and by how much is only written down, because it depends on the timing.',
    ),
    'edit-event': Assumption(
        'An edit brings MESSAGE_UPDATE, which can come before or after the reply to the request.',
        'view-store',
        'messages.basic',
    ),
    'second-response-40060': Assumption(
        'Within 3 s, Discord refuses a second response to an interaction with code 40060.',
        'interaction-response',
        'interactive',
    ),
    'late-response': Assumption(
        'After 3 s, Discord refuses a response with 40060 if there was one before, or with 10062.',
        'interaction-response',
        'interactive',
    ),
    'deferred-visibility': Assumption(
        'The first follow-up after a defer is private exactly if the defer was.', 'interaction-response', 'interactive'
    ),
    'update-has-interaction': Assumption(
        'Updates of replies to commands and clicks carry the deprecated field `interaction`.', 'view-store', 'interactive'
    ),
    'token-15-minutes': Assumption(
        'Follow-ups work for 15 minutes after an interaction.',
        'interaction-response',
        why_not='The person would have to wait that long.',
    ),
    'delivered-twice': Assumption(
        'Discord may deliver an interaction twice.',
        'interaction-response',
        'interactive',
        'It is reported if it happens. Nothing can make it happen.',
    ),
    'user-events-in-order': Assumption(
        'Discord delivers the events of one user in order.',
        'view-store',
        why_not="The program doesn't know in which order a person really clicked.",
    ),
}


def table() -> str:
    lines = [
        '| Assumption about Discord | Models | Checked by | Not checked, or only in part |',
        '| --- | --- | --- | --- |',
    ]
    lines += [f'| {a.text} | {a.models} | {a.scenarios or "-"} | {a.why_not or "-"} |' for a in ASSUMPTIONS.values()]
    return '\n'.join(lines) + '\n'


def unchecked() -> List[str]:
    return [key for key, assumption in ASSUMPTIONS.items() if not assumption.scenarios]


if __name__ == '__main__':
    print(table(), end='')
