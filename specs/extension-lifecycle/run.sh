#!/bin/bash
# usage: run.sh cfg...   runs each config at the same time (the wrapper limits real parallelism)
S=C:/Users/zacke/AppData/Local/Temp/claude/a0c1cad0ddf1b92b/d091695c-a3ac-44a6-acc6-ece6a92b0bbf/scratchpad/tla
mkdir -p /tmp/tlcout
for c in "$@"; do python $S/tlc.py $EXTRA -config $c.cfg ExtensionLifecycle.tla > /tmp/tlcout/$c.txt 2>&1 & done; wait
for c in "$@"; do echo "== $c: $(grep -E 'is violated|properties were violated|No error|rror:|exception' /tmp/tlcout/$c.txt | head -2 | tr '\n' ' ') | $(grep -E 'distinct states found' /tmp/tlcout/$c.txt | tail -1) | $(grep Finished /tmp/tlcout/$c.txt | cut -c1-30)"; done
