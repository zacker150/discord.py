"""LostSender: the server's external sender arrives while the call is not encrypted, then the call upgrades.

Discord documents that opcode 25 "may be sent immediately on voice gateway connection or at a later time".
"""

import asyncio

from fake_discord import ALICE, Discord, Mls, Peer, found, until


async def main():
    discord = Discord()
    mls = Mls(100)
    alice = Peer(mls, ALICE, 100)

    def begin(voice):
        voice.begin(0)
        voice.send(25, mls.sender)

    discord.on_connect = begin
    await discord.connect()
    voice = discord.voice
    voice.send(24, {'epoch': 1, 'protocol_version': 1})
    assert await until(voice.key_packages)

    rounds = 5
    proposals = mls.add(0, voice.key_packages()[-1])
    for i in range(rounds):
        result = alice.commit(proposals)
        alice.enter(commit=result.commit)
        voice.send(30, bytes([0, i + 1]) + result.welcome)
        assert await until(lambda: len(voice.key_packages()) > i + 1 or voice.count(23))
        if voice.count(23):
            break
        # The server's documented answer to opcodes 31 and 26: remove the bot, then add it with its new key package.
        alice.commit(mls.remove(i + 1, 1))
        proposals = mls.add(i + 1, voice.key_packages()[-1])
    session = discord.state.dave_session
    found(
        'LostSender',
        voice.count(31) == rounds and session.epoch is None,
        f'{rounds} valid welcomes, {voice.count(31)} refused (opcode 31), group={session.epoch}, acks={voice.count(23)}',
    )


asyncio.run(main())
