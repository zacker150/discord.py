"""Run every config with TLC, one after another, and compare with the expected result.

usage: python run_all.py <command that runs TLC> [NAME,NAME]
e.g.   python run_all.py "java -XX:+UseParallelGC -cp tla2tools.jar tlc2.TLC -workers 4"
The full output of each run is in NAME.out.  Liveness is checked once, on the complete graph (-lncheck final).
"""

import re
import shlex
import subprocess
import sys

# config: the property that must fail, or None if TLC must find no error
EXPECT = {
    'ReadyChunking': None,
    'Faults': None,
    'Queries': None,
    'Caching': None,
    'Restarts': None,
    'Reopened': None,
    'OldPython': None,
    'TwoGuilds': None,
    'OneShard': None,
    'TwoShards': None,
    'TwoShardsReopened': None,
    'Cleanups': None,
    'CleanupsReopened': None,
    'CleanupsShards': None,
    'CleanupsLive': None,
    'Stops': None,
    'QueriesClosed': None,
    'Liveness': None,
    'LivenessShards': None,
    'CoverageAsWritten': None,
    'CoverageAsWrittenShards': None,
    'AsWritten': 'any',
    'AsWrittenShards': 'any',
    'NoAnswer': 'RestCallsEnd',
    'GatherCancel': 'RestSessionReady',
    'SendKillsReady': 'RestClientReady',
    'SendKillsEvent': 'RestAnnounced',
    'LateGuild': 'RestAnnounced',
    'ShardClear': 'NoRequestFromOldSession',
    'WrongEvent': 'GuildEventsAreTrue',
    'OwnedSend': 'RestCallsEnd',
    'LostWakeup': 'RestCallsEnd',
    'Evicted': 'RestCallsEnd',
    'SwallowedCancel': 'ReadyIsNotEarly',
    'TaskRef': 'ReadyIsNotEarly',
    'Phantom': 'CacheMatchesDiscord',
    'Closing': 'NotReadyWhenClosed',
    'ClosingReopened': 'ReadyIsNotEarly',
    'QueuesKept': 'NoOldQueue',
    'CloseWaits': 'RestCloses',
    'ReaderGone': 'RestCloses',
    'ReaderGoneShards': 'RestCloses',
    'StoppedShard': 'RestCallsEnd',
    'HeldQuery': 'NoLateSend',
    'QueryLeak': 'NoQueryLeft',
    'CacheIgnored': 'CacheIsHonored',
    'Fails_CallsEnd': 'CallsEnd',
    'Fails_CloseReturns': 'CloseReturns',
    'Fails_ClientBecomesReady': 'ClientBecomesReady',
    'Fails_GuildsAreAnnounced': 'GuildsAreAnnounced',
    'Fails_MembersArrive': 'MembersArrive',
    'Fails_RestMembers': 'RestMembers',
    'Fails_SessionBecomesReady': 'SessionBecomesReady',
    'Fails_NoEventAfterClose': 'NoEventAfterClose',
    'Fails_NoOrphan': 'NoOrphan',
    'Fails_NoRequestForRemovedGuild': 'NoRequestForRemovedGuild',
    'Fails_NoRequestWithoutSend': 'NoRequestWithoutSend',
    'Fails_OneReadyTask': 'OneReadyTask',
    'VoiceSessions': None,
    'VoiceForgotten': 'NoVoiceOrphan',
    'VoiceForgottenClosed': 'ClosedMeansNoVoice',
    'VoiceForgottenShards': 'NoDeadCall',
    'VoiceEveryShard': 'OthersKeepTheirCall',
    'VoiceNeverBack': 'CallsComeBack',
    'VoiceLateJoin': 'ClosedMeansNoVoice',
    'VoiceLateJoinReopened': 'NoVoiceOrphan',
    'VoiceReopened': None,
    'VoiceSessionsShards': None,
    'VoiceCleared': None,
    'VoiceClearedDead': 'NoDeadCall',
    'VoiceClearedStuck': 'CallsComeBack',
    'VoiceCloseWaits': 'ClosedMeansNoVoice',
    'LargerShards': None,
    'Larger': None,
}


def run(name):
    expected = EXPECT[name]
    voice = 'VoiceCleared' if name.startswith('VoiceCl') else 'VoiceSessions'
    module = voice if name.startswith('Voice') else 'ReadyChunking'
    args = ['-noGenerateSpecTE', '-coverage', '1', '-lncheck', 'final', '-config', name + '.cfg', module + '.tla']
    with open(name + '.out', 'w') as f:
        subprocess.run(CMD + args, stdout=f, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    with open(name + '.out') as f:
        out = f.read()
    found = re.search(r'(?:Invariant|Action property|Temporal property) (\w+) (?:is|was) violated', out)
    complete = 'No error has been found' in out
    got = found.group(1) if found else 'no error' if complete else 'TLC FAILED'
    ok = complete if expected is None else bool(found) and expected in ('any', got)
    states = re.findall(r'([\d,]+) distinct states found', out)
    took = re.findall(r'^Finished in (.*) at', out, re.M)
    print(
        f'{"ok " if ok else "BAD"} {name:30} {got:24} distinct={states[-1] if states else "?":>9} {took[-1] if took else "?"}',
        flush=True,
    )
    return ok


CMD = shlex.split(sys.argv[1])
names = sys.argv[2].split(',') if len(sys.argv) > 2 else list(EXPECT)
sys.exit(not all([run(name) for name in names]))
