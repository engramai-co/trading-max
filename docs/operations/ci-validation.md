# Check what ran before a release

Use the [CI selection rules](../adr/0154-ci-required.md) to predict the checks.
The workflow log records what actually ran. Only `ci:full` requests more
testing. A label cannot excuse missing evidence.

## Inspect the merge

1. Open the PR's **CI required** job. The **Verify** step lists the tier
   and runtime fingerprints. A dash means the job supplied no fingerprint.
2. Find the **push** run for the merge commit, even if newer changes have
   already reached main. In **Detect operational changes**, read **Select
   checks**. A verified result names its source PR and run. Missing evidence
   selects a full run. A difference in runner image or tool version causes
   the affected job to run again.
3. In a frontend or backend test job, open **Verify scope and PR runtime**.
   Check for an unchanged scope, a matching runtime, or fresh execution.
   A short job alone does not prove reuse. The **CI required** job must
   succeed before release preparation.

From a checkout of the repository, replace `123` with the merged PR number.

```bash
pr=123
sha=$(gh pr view "$pr" --json mergeCommit --jq .mergeCommit.oid)
run=$(gh run list --workflow ci.yml --event push --branch main --commit "$sha" --json databaseId --jq '.[0].databaseId')
gh run view "$run" --json createdAt,jobs --jq '.createdAt, (.jobs[] | [.name, .startedAt, .completedAt, .conclusion] | @tsv)'
```

## Measure the right interval

Record PR wait time separately. Measure release latency from the first
main push run's creation to the successful deployment smoke check for
that same version. Include queue time, retries and deployment delay.
Compare releases of the same tier. A documentation-only merge with no
version change exercises selection but does not measure release latency.

In **Publish source release**, record **Install web dependencies for SBOM**
and **Build web for SBOM** separately. Add both durations when comparing
with older runs that combined them in **Build web release surface**.

Check the seven browser observations separately from the release gate.
Keep first-attempt failures in the record even after a successful retry.
For an interrupted release, follow the [recovery procedure](../../CONTRIBUTING.md#versioning-and-release-scope).
Verify the published tag and all three assets before deploying.
