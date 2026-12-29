# splits the tests over 4 processes
P=.venv/Scripts/python; T=specs/shard-supervisor/repro/test_shard_supervisor.py
names=$(grep -o "^async def test_[a-z_0-9]*" $T | sed 's/async def //'); i=0
for n in $names; do g=$((i%4)); eval "G$g=\"\$G$g $T::$n\""; i=$((i+1)); done
for g in 0 1 2 3; do eval "L=\$G$g"; timeout 100 $P -m pytest -q $L "$@" -p no:cacheprovider > /tmp/shardsup/r$g.txt 2>&1 & done; wait
cat /tmp/shardsup/r[0-3].txt
