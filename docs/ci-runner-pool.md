# CI: the self-hosted runner pool

The agent test shards of `python-tests.yml` can run on a self-hosted runner scale set labelled `phy-looper`.
The pool starts one ephemeral pod per job (destroyed afterwards) and runs at most 16 pods at once. It adds
concurrency next to GitHub-hosted runners; it is never the only place a check can run.

## Routing

The `route` job runs on a hosted runner, so it works when the pool is down. It prints the `{shard, runner}`
matrix that `agent-system` uses (`scripts/ci/phy_route.py`). Routing is a scheduling rule for our own runs; it is
not an access boundary (see "Who can run code on the pool").

- Pull requests from forks: the route job gives them hosted runners and makes no API call for them.
- Pull requests opened by a bot account (for example dependency updates): hosted.
- Events other than `pull_request` and `workflow_dispatch`: hosted.
- `workflow_dispatch` input `runner`: `hosted`, `phy` (all shards on the pool), or `auto` (the default).
- `auto` and same-repository pull requests: the pool takes at most `QUOTA` shards of one run (default 3), and the
  pool never holds more than `POOL_CAP` jobs at once in total (default 3); the rest of the shards stay hosted. The
  count is the `phy-looper` jobs queued or running in this repository's active runs (read with the default
  read-only token; the runners API is not used). The cap exists because the pods share one node and the database
  containers are not limited by the pod quota: with all 8 shards of a run on the pool, each shard took about 2.6
  times as long as a lone one and some timed out, so the pool is only faster than a hosted runner while it runs
  about 3 shards.
- Concurrent runs: the route job has a `concurrency` group (`phy-route`, `cancel-in-progress: false`), so runs
  decide one at a time. Shard jobs only exist after the route job and the `changes` job have finished, so a run
  that has routed but has no shard jobs yet still counts `QUOTA` slots for 10 minutes after its route job finished
  (`RESERVE_MIN`). Together this bounds the pool to `POOL_CAP` shards committed at any moment, except for a run whose
  `changes` job takes longer than 10 minutes. GitHub keeps only one waiting job per concurrency group: when several
  runs wait for the route job, the older waiting ones are cancelled and those runs' shards use the default hosted
  matrix, which is the safe outcome.
- The pool counts as unhealthy, and every shard goes hosted, when a `phy-looper` job created in the last 30 minutes
  waited more than 5 minutes to start or hit its 30-minute timeout, or when the count query fails. GitHub reports a
  timed-out job as `cancelled`, so a cancelled pool job counts only when it ran for nearly the whole timeout; a shard
  cancelled early by a newer push is not a signal.

### Changing the limits (no code change)

`QUOTA` and `POOL_CAP` come from the repository variables `PHY_SHARD_QUOTA` and `PHY_POOL_CAP` (Settings, Secrets
and variables, Actions, Variables). They take effect for the next run's route job.

- Accepted values: integers 0 to 8. Unset means the default (3). Anything else uses the default and prints one
  warning line in the route job's log.
- `0` in either variable sends every shard of pull-request and `auto` runs to hosted runners: this is the one-step
  rollback. It needs no pull request and no green CI. `workflow_dispatch` with `runner=phy` is explicit and ignores the
  variables.

### Queued pool jobs and re-runs

`timeout-minutes: 30` on the shard job covers a running job only; it does not count the time a job waits for a
runner, and GitHub's own limit for a queued job is far longer. The route job's health check (5 minutes, `T`) keeps
new runs away from a pool whose jobs are waiting, but a job that is already queued on the pool stays there. If a
run is stuck behind pool shards, use "Re-run all jobs": it runs the route job again, which now sees the long wait
and sends everything to hosted runners. Do not use "Re-run failed jobs": it reuses the earlier route output, so the
shard goes back to the pool. Cancelling the run and dispatching it again with `runner=hosted` also works.

Only the long test shards can move. `changes`, `route`, the dashboard, provenance and bridge jobs stay hosted.

## Who can run code on the pool

The boundary is the repository setting that requires approval before workflow runs from outside contributors'
pull requests start (in Actions, General, "Fork pull request workflows from outside collaborators"; the strictest
choice is to require approval for all outside contributors). Keep it on that choice for as long as any workflow can
use the pool, and review the pull request before approving a run for it.

Everything in this repository only sets scheduling policy. A pull request runs the workflow files and scripts it
carries, so a fork pull request that edits `runs-on` or `scripts/ci/phy_route.py` is not constrained by the route
job, the dispatch-only triggers or the input checks. Those keep our own workflows' runs in the right place; they do
not stop a fork pull request that brings its own workflow. Approvers should look closely at runs whose changes touch
`.github/` or `scripts/ci/` before approving them.

## Security

- No `pull_request_target`. No job that can run on the pool references `secrets.*`; the default `GITHUB_TOKEN` is
  read-only (`contents: read`, plus `actions: read` for the route job only).
- `scripts/ci/check_phy_workflows.py` parses the workflows and reports, for every pool-capable job: secrets or a
  write token in the job, in the workflow's top-level `env`/`defaults`, or in a job it needs; permissions other than
  `contents: read`; and, in a workflow that has such a job, any trigger outside `pull_request`, `workflow_dispatch`
  and `push`. `release.yml` and `installed-tests.yml` do not use the pool; nothing built on the pool is released.
  The check reads the files of the commit it runs on, so on its own it protects reviewed changes to main, not a
  pull request that edits the check.

## Pitfalls on the pool

- **Python's shared library.** `actions/setup-python` installs under the runner's tool cache. On the pool that is
  `_work/_tool`, and the Linux build it installs only finds `libpython` without `LD_LIBRARY_PATH` when it sits under
  `/opt/hostedtoolcache`, where the hosted images keep it. Anything started with a clean environment (the keepers,
  the MCP server, stand-in CLIs) then exits 127 with `error while loading shared libraries: libpython3.11.so.1.0`,
  and the tests that wait for those processes time out. The workflow therefore sets
  `AGENT_TOOLSDIRECTORY=/opt/hostedtoolcache` for the shard job (the value hosted images already use), creates and
  chowns that directory on the pool, and runs `env -u LD_LIBRARY_PATH python -c ...` right after setup-python so a
  regression fails in seconds instead of as a 30-minute timeout.
- **pytest worker count.** Pods report the whole node's CPU count; the real limit is the cgroup `cpu.max`.
  `phy_route.py workers` derives `-n` from it. Hosted runners keep `-n auto`.
- **PostgreSQL durability.** Each test builds its own schema, and with default settings PostgreSQL 16 syncs to disk
  for every index it creates; at 12 workers that wait dominates the shard. On the pool only, the throwaway service
  database runs with `fsync`, `synchronous_commit` and `full_page_writes` off and a larger `max_wal_size` and
  `shared_buffers`. This is safe because the database lives and dies with the job; hosted shards keep the defaults.
- **Not preinstalled.** Python 3.11 and `postgresql-client-16` are installed by every job (about 40 s more tool time
  than hosted).
