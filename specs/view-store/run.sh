T=C:/Users/zacke/AppData/Local/Temp/claude/a0c1cad0ddf1b92b/d091695c-a3ac-44a6-acc6-ece6a92b0bbf/scratchpad/tla/tlc.py
mod() { case $1 in ViewLife*|CancelledWait*|MadeOutsideLoop*|TimeoutChange*|LinkOnly*) echo ViewLife;; Modal*|EndTakesOthersModal*) echo ModalStore;; *) echo ViewStore;; esac; }
for c in "$@"; do (timeout 420 python $T $EXTRA -config $c.cfg $(mod $c).tla > $c.out 2>&1) & done; wait
for c in "$@"; do printf '%-28s ' $c; grep -E "^Error: .*(violated|constitutes)|No error|distinct states found, |^Finished in|Error: (Parsing|Attempted|TLC)|rror:.*xception" $c.out | grep -v Progress | sed 's/ states generated,/ gen/; s/ distinct states found,/ distinct/; s/ states left on queue./ left/; s/at (.*//' | tr '\n' ';'; echo; done
