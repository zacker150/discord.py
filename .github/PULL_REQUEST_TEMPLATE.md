<!--
Write for a reviewer who has not seen the code. Delete these comments.
Leave in sections whose answer is "none" or "not tested": say so in one line
instead of deleting them. Only Background can go.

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

If a diagram shows something that this PR changes, draw it twice, under **Before** and **After**. Don't mix both into
one diagram with notes. Keep the two the same up to the point where they differ, and highlight what differs,
red before and green after:

- Sequence diagram: put the steps between `rect rgba(248, 81, 73, 0.15)` and `end`. Green is `rgba(46, 160, 67, 0.15)`.
- Flowchart: `style NodeName fill:#f8514926,stroke:#f85149`. Green is `fill:#2ea04326,stroke:#2ea043`.

Call out every runtime behavior change, including small ones a reviewer could miss.
-->

## Background

<!-- Only the Discord terms needed below. Leave this section out if there are none. -->

## Proof

<!--
Evidence that the change works and is correct, strongest first. Each claim should be
something a reviewer could rerun. Aim for as many of these as apply:

- **E2E test against the real thing.** Run it against the real Discord with test bots,
  not only against the fakes in `tests/fakes`. If Discord won't misbehave on request,
  put a relay in between that cuts, delays or drops what the bug needs.
  Report what you saw: numbers, timings, counts, log lines.
  If users can see the difference in Discord, attach a short video of the same steps before and after, with captions
  that say what happens and what to look at.
- **Fails before, passes after.** Name a test that
  fails on `master` (or on the commit before the fix) and passes here. A test
  that never failed proves nothing. If this relies on a new test, then describe
  what the test does, and how does it prove it.
- **Mutation check.** Break the fix on purpose (remove the guard, revert the
  line) and show which test catches it.
- **Old vs new.** For a refactor or migration, run `master` and this branch
  on the same input and compare the outputs.
- **Cases nobody thought of.** A comparison with something independent, such as a formal model or
  Python's own behaviour, and the limits within which it holds.
-->

## Not verified

<!-- What you could not or did not check, and why: a secret you don't have,
hardware that wasn't available, a path only production reaches. Also list
known gaps you chose not to fix, and failures that are pre-existing (say how
you know: "`master` does the same"). Write "Nothing" only if that is true. -->
-

## Reference

<!-- Details that few readers need, each folded in <details>: tests, properties, options, how to run. -->
