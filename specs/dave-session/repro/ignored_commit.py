"""IgnoredCommitAcked and PhantomExecuted: a commit davey ignored is reported as ready, and as executed.

Pass the name of the bug to check.
"""

import asyncio
import sys

from fake_discord import ALICE, BOB, Discord, Mls, Peer, found, until


async def main():
    discord = Discord()
    executed = []
    discord.bot.on_dave_transition_executed = lambda *args: executed.append(args)
    await discord.connect()
    voice, mls = discord.voice, Mls(100)
    alice, bob = Peer(mls, ALICE, 100), Peer(mls, BOB, 100)
    voice.send(25, mls.sender)
    assert await until(voice.key_packages)

    # A damaged welcome, then the commit that was already on its way.
    voice.send(30, b'\x00\x07' + b'damaged')
    commit = alice.commit(mls.add(0, bob.dave.get_serialized_key_package())).commit
    voice.send(29, b'\x00\x08' + commit)
    assert await until(lambda: voice.count(31))
    await asyncio.sleep(0.05)
    ready = [frame['d']['transition_id'] for frame in voice.sent if isinstance(frame, dict) and frame['op'] == 23]
    refused = [frame['d']['transition_id'] for frame in voice.sent if isinstance(frame, dict) and frame['op'] == 31]
    # The server executes both for the rest of the call.
    voice.send(22, {'transition_id': 7})
    await asyncio.sleep(0.05)
    phantom = list(executed)
    print(f'refused={refused} ready={ready} group={discord.state.dave_session.epoch} executed callback={phantom}')
    found(sys.argv[1], ready == [8] if sys.argv[1] == 'IgnoredCommitAcked' else phantom == [(7, 1)], '^')


asyncio.run(main())
