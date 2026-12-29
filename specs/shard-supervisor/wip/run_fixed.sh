cd /tmp/shardsup/fixed
names=$(grep -o "^async def test_[a-z_0-9]*" C:/Users/zacke/.t3/worktrees/discord.py/t3-e25f7f57-41573e542a89e8ef/specs/shard-supervisor/repro/test_shard_supervisor.py | sed 's/async def //'); i=0
for n in $names; do g=$((i%4)); eval "G$g=\"\$G$g C:/Users/zacke/.t3/worktrees/discord.py/t3-e25f7f57-41573e542a89e8ef/specs/shard-supervisor/repro/test_shard_supervisor.py::$n\""; i=$((i+1)); done
for g in 0 1 2 3; do eval "L=\$G$g"; timeout 100 C:/Users/zacke/.t3/worktrees/discord.py/t3-e25f7f57-41573e542a89e8ef/.venv/Scripts/python -m pytest -q --rootdir=C:/Users/zacke/.t3/worktrees/discord.py/t3-e25f7f57-41573e542a89e8ef/specs $L "$@" -p no:cacheprovider > /tmp/shardsup/f$g.txt 2>&1 & done; wait
cat /tmp/shardsup/f[0-3].txt
