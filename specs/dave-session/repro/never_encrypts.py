"""NoDaveyTransitions: an ordinary join to a DAVE call. The bot is welcomed, the server executes, and no audio leaves."""

import asyncio

from fake_discord import ALICE, Discord, Mls, NEW_DAVEY, Peer, found, until


async def main():
    discord = Discord()
    await discord.connect()
    voice, mls = discord.voice, Mls(100)
    alice = Peer(mls, ALICE, 100)

    voice.send(25, mls.sender)
    assert await until(voice.key_packages)
    result = alice.commit(mls.add(0, voice.key_packages()[-1]))
    alice.enter(commit=result.commit)
    voice.send(30, b'\x00\x07' + result.welcome)
    acked = await until(lambda: voice.count(23))
    voice.send(22, {'transition_id': 7})
    await asyncio.sleep(0.05)

    session = discord.state.dave_session
    detail = f'welcomed={session.status}, acked={acked}, ready={discord.bot.dave_ready}'
    for _ in range(5):
        discord.bot.send_audio_packet(b'\xfcopus frame', encode=False)
    await asyncio.sleep(0.05)
    heard = [alice.hears(frame) for frame in voice.audio]
    detail += f', frames sent=5 dropped={discord.bot._dave_frames_dropped} heard={len(heard)}'
    if NEW_DAVEY and not heard:  # The two calls the library leaves out are all that is missing.
        session.prepare_transition(7, 1)
        session.execute_transition(7)
        discord.bot.send_audio_packet(b'\xfcopus frame', encode=False)
        assert await until(lambda: voice.audio)
        detail += f'; after prepare_transition + execute_transition heard={alice.hears(voice.audio[-1])!r}'
    found('NoDaveyTransitions', not heard, detail)


asyncio.run(main())
