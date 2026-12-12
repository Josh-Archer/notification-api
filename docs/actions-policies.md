# GitHub Actions execution policies

Who may trigger workflows in this repo is controlled by GitHub's
[workflow execution protections](https://docs.github.com/en/actions/how-tos/administer/control-workflow-execution)
(Settings → Actions → Policies), not by the workflow files. The desired state
lives in [`.github/actions-policies.json`](../.github/actions-policies.json).

## Why (issue #63)

On 2026-11-29 a repo policy **"Owner-only Actions execution"** was created
that targets every workflow (`~ALL`) and allows only `Josh-Archer`. From then
on every run triggered by `archer-grok-bots` (PR pushes, merges to `main`)
ended in `startup_failure` with no jobs and the annotation:

```
Actor is not allowed to trigger Actions workflows. Workflow file: '.github/workflows/ci.yml'.
```

The sibling repos (for example `agent-meter`, `terraform-provider-pushover`)
got the same owner-only policy **plus** a "Scoped workflow automation" policy
for their CI workflow that also allows `archer-grok-bots`, with CI excluded
from the owner-only policy. This repo only got the owner-only half.

## Desired state

| Workflow | Policy | Allowed actors |
|---|---|---|
| `ci.yml` | Scoped workflow automation ci | Josh-Archer, archer-grok-bots |
| `docker-publish.yml` and any new workflow | Owner-only Actions execution (all workflows except `ci.yml`) | Josh-Archer |

Every active policy that matches a workflow is enforced; the actor must be
allowed by all of them. Image publishing stays owner-only, so a bot merge to
`main` still skips `docker-publish.yml` (re-run it or use `workflow_dispatch`
as Josh-Archer). To let the bot publish too, add the file to the scoped
policy's `include`, remove it from the owner-only policy's `exclude`, flip the
`expect` entry, and apply.

## Tooling

```bash
python3 scripts/actions_policy.py lint                     # offline; also run by `cargo test`
python3 scripts/actions_policy.py explain archer-grok-bots .github/workflows/ci.yml --live
python3 scripts/actions_policy.py check                    # live vs file, exit 1 on drift
python3 scripts/actions_policy.py apply --dry-run
python3 scripts/actions_policy.py apply                    # needs repo admin (gh auth as Josh-Archer)
```

`apply` creates missing policies before narrowing existing ones, never deletes
a policy, and is idempotent. `lint` fails if a workflow file is not covered by
any policy, a pattern matches no workflow, or an `expect` case breaks.
