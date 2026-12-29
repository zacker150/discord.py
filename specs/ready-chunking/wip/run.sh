# usage: run.sh STOP cfg...   runs all at once, prints a summary
export JAVA_TOOL_OPTIONS="-Dtlc2.TLC.stopAfter=$1"; shift
T=C:/Users/zacke/AppData/Local/Temp/claude/a0c1cad0ddf1b92b/d091695c-a3ac-44a6-acc6-ece6a92b0bbf/scratchpad/tla/tlc.py
for c in "$@"; do (python $T -lncheck final -coverage 1 -config $c.cfg ReadyChunking.tla > /tmp/rc/$c.log 2>&1) & done; wait
for c in "$@"; do printf "%s: " $c; grep -E "^Error: (Inv|Temp|Action)|is violated|No error|distinct states found, [0-9]+ states left|Finished in|rror:" /tmp/rc/$c.log | grep -v Progress | cut -c1-160 | tr '\n' ';'; echo; done
