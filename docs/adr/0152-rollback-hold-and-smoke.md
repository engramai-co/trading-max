# ADR-0152 · Hold deliberate rollbacks and gate cutover on protected-main smoke

Accepted.

A scheduled release check can reverse an operator's rollback within five
minutes. The private control plane records a hold in the runner's home before
an explicit downgrade. It survives release directory switches and failed
attempts. Implicit requests continue checking the running version. Unreadable
or invalid holds remain effective until manual resume with an empty ref.

Ops pins main for implicit releases and the target for manual SHAs. The
product verifies ancestry and stages that revision's smoke before cutover.
During `checking`, run the candidate's smoke and, if different, the staged
script. Either failure restores the previous release. Verify recovery with
its own smoke so newer checks cannot undo a rollback. Historical deployment
scripts retain their original gates.
