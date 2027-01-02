"""Writes the .cfg files. Each one says what TLC must report."""

OBJECTS = [
    'Leftovers',
    'GlobalLeftovers',
    'RestStores',
    'SecondGuild',
    'ReplacedObjects',
    'SelfInThread',
    'OldGuild',
    'StageLink',
    'EmptyVoiceState',
]
MEMBERS = ['Ghosts', 'OldAnswer', 'StaleUser', 'PartialUser', 'StuckLarge']
INV = {
    'GuildCache': 'TypeOK CacheMatchesServer GlobalMatchesGuild OnlyVoiceHasEntry ThreadSelfIsTrue StageLinkIsTrue MessageFollows MessageGuildIsCached AuthorGuildIsCached',
    'MemberCache': 'TypeOK GhostsAreKnown ChunkedIsTrue CountIsRight LargeIsRight JoinIsHeard NothingRaises BotIsCached RolesAreRight NamesAreRight NobodyFalselyOnline BotIsOnline ListIsLoaded',
}
PROP = {'GuildCache': 'NothingValidLost EventuallyRight BackOnline', 'MemberCache': 'ValidMembersStay MembersSettle'}
ACTION = {'GuildCache': 'NothingValidLost', 'MemberCache': 'ValidMembersStay'}
O = dict(Sharded=True, Thread=False, MaxChanges=4, MaxGaps=2, MaxReads=2)
M = dict(
    Users='{b, u, v}',
    Presences=True,
    Joined=True,
    Voice=True,
    Chunk=True,
    Large=3,
    Kinds='{"role", "name"}',
    MaxChanges=3,
    MaxGaps=2,
    MaxAsks=1,
)


def value(v):
    return {True: 'TRUE', False: 'FALSE'}.get(v, v) if isinstance(v, bool) else v


def cfg(name, module, note, fixed=None, inv=None, prop='', mutant='', **changes):
    every = OBJECTS if module == 'GuildCache' else MEMBERS
    fixed = every if fixed is None else fixed
    constants = {**(O if module == 'GuildCache' else M), **changes}
    lines = [f'\\* {note}', 'SPECIFICATION Spec', 'CONSTANTS']
    if module == 'MemberCache':
        lines.append('    b = b  u = u  Bot = b' if 'v' not in constants['Users'] else '    b = b  u = u  v = v  Bot = b')
    lines += [f'    {k} = {value(v)}' for k, v in constants.items()]
    lines += ['    Fixed = {%s}' % ', '.join(f'"{b}"' for b in fixed), f'    Mutant = "{mutant}"', 'CHECK_DEADLOCK FALSE']
    if inv is None:
        inv = INV[module]
    if inv:
        lines.append(f'INVARIANTS {inv}')
    if prop:
        lines.append(f'PROPERTIES {prop}')
    open(f'{name}.cfg', 'w', newline='\n').write('\n'.join(lines) + '\n')


def good(name, module, note, **changes):
    cfg(
        name, module, f'Every bug fixed. TLC must find no error. {note}', prop=changes.pop('prop', ACTION[module]), **changes
    )


def bug(name, module, without, prop, kind='inv', note='', **changes):
    every = OBJECTS if module == 'GuildCache' else MEMBERS
    cfg(
        name,
        module,
        f'Every bug fixed but {without}. TLC must report {prop}.{note}',
        [b for b in every if b != without],
        prop if kind == 'inv' else '',
        prop if kind == 'prop' else '',
        **changes,
    )


G, C = 'GuildCache', 'MemberCache'
good('GuildCache', G, 'With shards.')
good('OneShard', G, 'Without shards.', Sharded=False)
good('GuildLive', G, 'Liveness.', prop=PROP[G], MaxChanges=3, MaxReads=1)
good('GuildDeep', G, 'More changes.', MaxChanges=6, MaxGaps=3, MaxReads=2)
good('WalkGuild', G, 'graph.py writes its states for the conformance test.', MaxChanges=2, MaxGaps=2, MaxReads=1)
good('WalkGuildOneShard', G, 'The same without shards.', Sharded=False, MaxChanges=2, MaxGaps=2, MaxReads=1)
good('WalkThread', G, 'The same, and there is a thread from the start.', Thread=True, MaxChanges=2, MaxGaps=2, MaxReads=1)
cfg('GuildAsWritten', G, 'The library before the fixes. TLC must find an error.', [])
bug('Leftovers', G, 'Leftovers', 'CacheMatchesServer')
bug('LeftoversStay', G, 'Leftovers', 'EventuallyRight', 'prop', ' They stay for good.', MaxChanges=2, MaxGaps=1, MaxReads=0)
bug('GlobalLeftovers', G, 'GlobalLeftovers', 'GlobalMatchesGuild')
bug('RestStores', G, 'RestStores', 'GlobalMatchesGuild')
bug('SecondGuild', G, 'SecondGuild', 'GlobalMatchesGuild')
bug('SecondGuildMessages', G, 'SecondGuild', 'MessageGuildIsCached')
bug('ReplacedObjects', G, 'ReplacedObjects', 'MessageFollows')
bug('ReplacedThread', G, 'ReplacedObjects', 'ThreadSelfIsTrue')
bug('SelfInThread', G, 'SelfInThread', 'ThreadSelfIsTrue')
bug('OldGuild', G, 'OldGuild', 'MessageFollows')
bug('OldGuildAuthor', G, 'OldGuild', 'AuthorGuildIsCached')
bug('OldGuildRemoved', G, 'OldGuild', 'MessageGuildIsCached')
bug('StageLink', G, 'StageLink', 'StageLinkIsTrue')
bug('EmptyVoiceState', G, 'EmptyVoiceState', 'OnlyVoiceHasEntry')

good('MemberCache', C, 'All intents, and the library loads all members.')
good(
    'NoPresences',
    C,
    'Without the presences intent the snapshot has only the bot and who is in voice.',
    Presences=False,
    Kinds='{"role", "voice"}',
)
good('NoChunking', C, 'chunk_guilds_at_startup=False', Chunk=False, MaxAsks=2)
# chunk(cache=True) adds members in the two configs without the details. It can give them old ones, a limit of ../ready-chunking.
rough = INV[C].replace(' RolesAreRight NamesAreRight', '')
few = dict(Joined=False, Chunk=False, Presences=False, MaxChanges=4)
good('VoiceOnly', C, 'Only members in voice are cached.', **few, Kinds='{"voice", "role", "name"}', MaxAsks=0)
good('VoiceOnlyAsks', C, 'The same, and the bot loads all members.', **few, Kinds='{"voice", "role"}', inv=rough)
good('NothingCached', C, 'MemberCacheFlags.none()', Voice=False, **few, Kinds='{"name"}', MaxAsks=0)
good('NothingCachedAsks', C, 'The same, and the bot loads all members.', Voice=False, **few, Kinds='{"name"}', inv=rough)
good('SmallGuild', C, 'The snapshot has everybody.', Large=9, Kinds='{"role", "online"}')
good('Status', C, 'Presence updates.', Kinds='{"online"}', MaxChanges=4)
good(
    'SharedUser', C, 'The members are in another server, too, and share their User.', Large=2, Kinds='{"elsewhere", "name"}'
)
good('MembersLive', C, 'Liveness.', prop=PROP[C], Kinds='{"role"}')
good('MembersDeep', C, 'More changes.', Kinds='{"role", "voice"}', MaxChanges=5, MaxGaps=2, MaxAsks=1)
walk = 'graph.py writes its states for the conformance test. '
kinds = '{"role", "name", "online", "voice"}'
two = dict(Users='{b, u}', Large=2, MaxChanges=2)
good('WalkMembers', C, walk + 'All intents.', **two, Kinds=kinds)
good(
    'WalkGhosts',
    C,
    walk + 'Three members, so that one can leave and the snapshot is incomplete.',
    Large=2,
    MaxChanges=2,
    Kinds='{}',
)
good(
    'WalkOffline',
    C,
    walk + 'No presences, and the library loads no members.',
    **two,
    Kinds=kinds,
    Presences=False,
    Chunk=False,
)
good('WalkVoiceOnly', C, walk + 'Only members in voice are cached.', **{**few, **two}, Kinds='{"voice", "role"}', inv=rough)
cfg('MembersAsWritten', C, 'The library before the fixes. TLC must find an error.', [])
bug('Ghosts', C, 'Ghosts', 'GhostsAreKnown')
bug('GhostsChunked', C, 'Ghosts', 'ChunkedIsTrue', Large=2)
bug('GhostsJoin', C, 'Ghosts', 'JoinIsHeard')
bug('GhostsCount', C, 'Ghosts', 'CountIsRight')
bug('GhostsRoles', C, 'Ghosts', 'RolesAreRight')
bug('GhostsOnline', C, 'Ghosts', 'NobodyFalselyOnline', Kinds='{"online"}')
bug('GhostsStay', C, 'Ghosts', 'MembersSettle', 'prop', ' They stay for good.', MaxChanges=2, MaxGaps=1, MaxAsks=0)
bug('OldAnswer', C, 'OldAnswer', 'GhostsAreKnown')
bug('StaleUser', C, 'StaleUser', 'NamesAreRight')
bug('PartialUser', C, 'PartialUser', 'NothingRaises', Kinds='{"online"}')
bug('StuckLarge', C, 'StuckLarge', 'LargeIsRight')
for mutant, prop, kind in [
    ('TrustSnapshot', 'ValidMembersStay', 'prop'),
    ('NotOpen', 'GhostsAreKnown', 'inv'),
    ('ChunkedByCount', 'ChunkedIsTrue', 'inv'),
    ('AnswerKeepsGhosts', 'GhostsAreKnown', 'inv'),
    ('AnswerUndoesName', 'NamesAreRight', 'inv'),
    ('ForgetsElsewhere', 'NamesAreRight', 'inv'),
    ('LargeWhenLooking', 'ListIsLoaded', 'inv'),
]:
    cfg(
        'Mutant' + mutant,
        C,
        f'Every bug fixed, but the fix is wrong. TLC must report {prop}.',
        None,
        prop if kind == 'inv' else '',
        prop if kind == 'prop' else '',
        mutant,
        Large=2,
        **{'AnswerUndoesName': dict(Kinds='{"online"}'), 'ForgetsElsewhere': dict(Kinds='{"elsewhere"}')}.get(mutant, {}),
    )
