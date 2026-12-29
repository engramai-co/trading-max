# ADR-0152 · Hold deliberate rollbacks and gate cutover on protected-main smoke

Accepted.

A scheduled release check can reverse an operator's rollback within five
minutes. The private control plane records a hold in the runner's home before
an explicit downgrade. It survives release directory switches and failed
attempts. Implicit requests continue checking the running version. Unreadable
or invalid holds remain effective until manual resume with an empty ref.
After direct recovery, a manual hold must match the active protected SHA.
It is confirmed independently of the next version tag.

The controller exits with 80 only after an automatic rollback completes
and records `rolled-back`. Ops pauses automatic retries of that exact SHA.
The job still fails. A different release or manual retry can proceed.
Pre-cutover errors keep their previous retry behavior. While paused or
held, run the active protected commit's smoke.

Ops pins main for implicit releases and the target for manual SHAs. The
product verifies ancestry and stages that revision's smoke before cutover.
During `checking`, run the candidate's smoke and, if different, the staged
script. Either failure restores the previous release. Verify recovery with
its own smoke so newer checks cannot undo a rollback. Historical deployment
scripts retain their original gates. Upgrade ops first. Historical controllers
without the exit signal still require a manual hold after rollback.

## Proposed rehearsal with a separate runner

The rehearsal is optional and disabled by default.
A runner that can supply a SHA or a resume flag can bypass implicit release
selection or undo a rollback. In the [isolated profile](../../deploy/macos/README.md#rehearse-deployment-account-isolation)
the runner may only signal a poll. The service account independently checks
the published release and owns the controller, hold, smoke and recovery.
Manual targeting and resume stay in the service session. This proposal
does not change the default deployment or establish host isolation.
