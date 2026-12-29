# usage: tlc.sh module cfg [flags]
m=$1; c=$2; shift 2
python C:/Users/zacke/AppData/Local/Temp/claude/a0c1cad0ddf1b92b/d091695c-a3ac-44a6-acc6-ece6a92b0bbf/scratchpad/tla/tlc.py "$@" -config $c.cfg $m.tla > /tmp/ap/$c.out 2>&1
