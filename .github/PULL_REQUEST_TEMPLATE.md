<!--
Write for a reviewer who has not seen the code. Delete these comments.
Leave in sections whose answer is "none" or "not tested": say so in one line
instead of deleting them.

CI already runs tests. Passing CI is the starting point, not the proof. "Proof" is for
evidence that CI can't give.
-->
## Why

<!-- 
Describe the problem in a sentence or two. 
For a bug, list out the steps to reproduce. 
For a feature, a short sentence of why it is needed. 
-->


## Changes

<!-- 
Walk the reader through the changes in the PR, using Greptile-style mermaid diagrams as appropriate. 
Call out every runtime behavior change, including small ones a reviewer could miss. 
-->

## Background

<!-- Only the Discord terms needed below. Leave this section out if there are none. -->

## Proof

<!--
Evidence that the change works and is correct. "All tests pass" is not proof. Use what applies:
- The same scenario before and after, with the real output.
- A comparison with something independent: the real Discord, Python's own behaviour, a formal model.
- Why no case was missed, and within which limits.
-->

<!--
Evidence that the change works, strongest first. Each claim should be
something a reviewer could rerun. Aim for as many of these as apply:

- **E2E test against the real thing.** Run it against the real system, not only mocks:
  - bot changes: the live `ducky` container, real LLM turns, Discord voice
    (needs a listener in the channel)
  - training and review: the real scheduler binary, the real worker image,
    real data or a copy of it
  - frontend: a browser on the local stack, with screenshots above
  - gateway: the integration suite plus requests by hand
  Report what you saw: numbers, timings, counts, log lines.
- **Fails before, passes after.** Name a test that
  fails on `main` (or on the commit before the fix) and passes here. A test
  that never failed proves nothing. 
- **Mutation check.** Break the fix on purpose (remove the guard, revert the
  line) and show which test catches it.
- **Old vs new.** For a refactor or migration, run `main` and this branch
  on the same input and compare the outputs.
-->

## Not verified

<!-- What you could not or did not check, and why: a secret you don't have,
hardware that wasn't available, a path only production reaches. Also list
known gaps you chose not to fix, and failures that are pre-existing (say how
you know: "`main` does the same"). Write "Nothing" only if that is true. -->
- 

## Reference

<!-- Details that few readers need, each folded in <details>: tests, properties, options, how to run. -->
