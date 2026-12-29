# usage: tl.sh cfg... ; runs concurrently from the spec dir
T=C:/Users/zacke/AppData/Local/Temp/claude/a0c1cad0ddf1b92b/d091695c-a3ac-44a6-acc6-ece6a92b0bbf/scratchpad/tla/tlc.py
cd C:/Users/zacke/.t3/worktrees/discord.py/t3-e25f7f57-41573e542a89e8ef/specs/shard-supervisor
for c in "$@"; do (python $T $EXTRA -lncheck final -config $c.cfg ShardSupervisor.tla) > /tmp/shardsup/$c.txt 2>&1 & done; wait
for c in "$@"; do echo "== $c: $(grep -E 'No error|is violated|were violated|Temporal prop|^Error|distinct states found, 0|Finished in|depth' /tmp/shardsup/$c.txt | sort -u | tr '\n' '|' | cut -c1-420)"; done
rm -rf states *_TTrace_*
