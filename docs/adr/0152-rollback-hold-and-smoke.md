# ADR-0152 · Hold deliberate rollbacks and gate cutover on protected-main smoke

Accepted.

A scheduled release check can reverse an operator's rollback within five
minutes. The private control plane records a hold in the runner's home before
an explicit downgrade. It survives release directory switches and failed
attempts. Implicit requests continue checking the running version. Unreadable
or invalid holds remain effective until manual resume with an empty ref.

The gate on protected main can change independently of a release tag. Ops
passes the main SHA it fetched. The product verifies ancestry and stages that
revision's smoke script alongside the controller before stopping services.
During `checking`, run the candidate's smoke and, when different, this final
script before recording `healthy`. A failure restores the previous runtime.
Verify recovery with its own smoke so a newer check cannot block restoration.
Historical deployment scripts retain their original gates.
