"""All shards lose the gateway for a while. On the library as it is, only the one that is being tried loses its session."""

import asyncio

from discord.gateway import DiscordWebSocket

from harness import running, until
from test_shard_supervisor import is_up, works


@works
async def test_an_outage_costs_one_session_not_one_per_shard(monkeypatch):
    sent = []

    def record(kind, original):
        async def send(ws):
            await original(ws)
            sent.append(kind)

        return send

    monkeypatch.setattr(DiscordWebSocket, 'identify', record('IDENTIFY', DiscordWebSocket.identify))
    monkeypatch.setattr(DiscordWebSocket, 'resume', record('RESUME', DiscordWebSocket.resume))
    async with running(monkeypatch, shards=4) as (server, bot, _, task):
        sent.clear()
        server.refuse = True  # The gateway answers 503, as in an outage at Discord.
        await asyncio.gather(*(server.live(shard)[0].drop() for shard in range(4)))
        await asyncio.sleep(1.0)
        server.refuse = False
        await until(lambda: all(is_up(server, bot, shard) for shard in range(4)), 'not every shard came back', 10)
        assert sent.count('IDENTIFY') <= 1, f'four sessions could be resumed, and the bot sent {sorted(sent)}'
