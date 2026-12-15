# CI: the self-hosted runner pool

The agent test shards of `python-tests.yml` can run on a self-hosted runner scale set labelled `phy-looper`.
The pool starts one ephemeral pod per job (destroyed afterwards): a job container with 12 CPUs and 16 GiB and a
Docker container (15 GiB) that runs the job's service database. It adds concurrency next to GitHub-hosted runners; it
is never the only place a check can run. What the pool's side provides is in "The runner side" below.

## What was measured

All numbers are from this branch's head, not from a merge to main, so shard contents differ slightly from a PR's.

- **The bottleneck is the node's disk, not CPU.** The pods share one node (48 cores, 96 threads) with a single NVMe
  disk. With eight databases on that disk it was 86 to 98 percent busy at about 320 MB/s while the CPU was 23 to 26
  percent busy and the pods' quota never throttled. Each test builds its own schema, so the databases write a lot.
- **Database data on a tmpfs removes it.** With the data directory in memory (pool shards only) the disk dropped to
  5 to 7 percent, every timeout-type failure disappeared, and a shard's test time with eight shards at once fell
  from 1233 to 1399 s to 607 to 709 s.
- **Four pods per run, `-n 12`, split by four.** One run of four pods took 15.1 min from creation to the last shard
  (tests 673 to 760 s, CPU 53 percent); two such runs at once took 23.5 min each. Eight pods at `-n 6` took 15.9 min
  (twice the pods for the same time), eight pods at `-n 12` 16.5 min (CPU 88 percent). Hosted runs stay split by eight
  with `-n auto`.
- **At most 10 pods started at once** in the trials, although the scale set allows 16: with one run holding 8 pods,
  a second run got 2 and its other shards queued about 10 min. Observed, source not confirmed (a scale-set limit or
  the node's allocatable resources). The cap is now 6, set by the node's memory (see "The runner side"); two runs
  of four at once no longer fit.
- Expected PR wall clock on the pool shards: about 15 min for one run (two at once took about 23.5 min under the
  earlier cap of 8; under the cap of 6 a second run goes hosted). These
  exclude the time the small hosted jobs wait for a hosted runner; that wait is why the summary job moves to the pool
  when every shard is there.

## Routing

The `route` job runs on a hosted runner, so it works when the pool is down. It prints the `{shard, total, runner}`
matrix that `agent-system` uses (`scripts/ci/phy_route.py`). Routing is a scheduling rule for our own runs; it is
not an access boundary (see "Who can run code on the pool").

- Pull requests from forks: the route job gives them hosted runners and makes no API call for them.
- Pull requests opened by a bot account (for example dependency updates): hosted.
- Events other than `pull_request` and `workflow_dispatch`: hosted.
- `workflow_dispatch` input `runner`: `hosted`, `phy` (the pool's four shards), or `auto` (the default).
- `auto` and same-repository pull requests are **all or nothing**. `in_flight` is the number of `phy-looper` jobs
  queued or running in this repository's active runs (any workflow, `review-tests` included; read with the default
  read-only token, the runners API is not used) plus the pods reserved by runs that have routed but not yet created
  their shard jobs (below). If `POD_CAP - in_flight >= PER_RUN` the whole run goes to the pool: `PER_RUN` shards
  (default 4), split by `PER_RUN` (`LOOPER_TEST_SHARD k/4`), each with `-n` from the pod's cgroup CPU limit. Otherwise
  the whole run is hosted: 8 shards, split by 8, `-n auto`. A run never mixes the two splits: one shard left on a
  hosted runner would put the hosted queue back in charge of the run's wall clock.
- When every shard is on the pool, a hosted `Pool watchdog` job watches the run (below). The summary job (the
  required check "Agent system tests") runs on the pool only when the pool shards all succeeded; after a failure or a
  cancel it runs hosted, because it runs under `always()` and would otherwise wait in a lost pool's queue.
- Concurrent runs: the route job's `concurrency` group is per run (`phy-route-<run id>`, `cancel-in-progress:
  false`), so it never waits for or cancels another run's route job. A group shared by all runs keeps only one waiting
  job, and two runs dispatched together cancelled each other's route job (a whole run was cancelled). Runs are
  therefore not serialized; each route job instead counts earlier runs (`run_id < own_run`) whose route job is still queued or running,
  or finished less than 10 minutes ago without shard jobs yet, as `PER_RUN` reserved pods (`RESERVE_MIN`; a run that
  decided hosted reserves too, which is conservative). Breaking ties by `run_id` ensures concurrent pushes on an idle
  pool give the earliest run the pool instead of mutually yielding to hosted runners. Shard jobs only exist after the route job and the `changes` job
  have finished, which is why the reservation is needed. A run whose shards all ran on the pool and succeeded, and
  whose summary job does not exist yet (it waits for the hosted prerequisites), reserves 1 pod for that job; once
  created and queued, the job counts in `in_flight` instead. Bound: two `auto` route jobs that run at the same instant see each other (both are queued or running), so
  `auto` runs never commit more than `POD_CAP` pods. What can exceed it: a dispatch with `runner=phy` (it skips the
  rule), review-test pods (counted while they are queued or running, but they start independently of any route
  decision), a run whose `changes` job takes longer than 10 minutes (it stops reserving), and the listing lag of the
  Actions API (a job created a moment ago may not be listed yet). The health fallback and the watchdog below absorb
  these.
- The CI-shard tests (`tests/test_ci_shards.py`) collect the whole suite several times, about 11 minutes together.
  On a shard they were the critical path (the shard holding them ran about 19 minutes against 13 to 15 for the
  others). The shards now run with `--ignore=tests/test_ci_shards.py` and a hosted job, `Shard partition tests`, runs
  that file in parallel with them; it is part of the required check "Agent system tests". The real-tree shard check
  (`real_collection` marker) alone drives 14 full collect-only subprocesses, so that job deselects it and a second
  hosted job, `Real collection shard check`, runs just that test; both jobs are inputs of the required check.
- The pool counts as unhealthy, and the whole run goes hosted, when a `phy-looper` job created in the last 30 minutes
  waited more than 5 minutes to start or hit its 35-minute timeout, or when the count query fails. GitHub reports a
  timed-out job as `cancelled`, so a cancelled pool job counts only when it ran for nearly the whole timeout; a shard
  cancelled early by a newer push is not a signal. The test step is interrupted 4 minutes before the job limit
  (`INTERRUPT_MARGIN_MINUTES` in the workflow, read by the route script from there), so a slow shard usually ends as
  `failure`, not as a timeout: a `failure` whose run time reached that deadline counts as a timeout, an ordinary early
  test failure does not.

### Changing the limits (no code change)

`POD_CAP` and `PER_RUN` come from the repository variables `PHY_POD_CAP` and `PHY_RUN_PODS` (Settings, Secrets
and variables, Actions, Variables). They take effect for the next run's route job.

- `PHY_POD_CAP`: integer 0 to 6, default 6 (one run of four pods plus room for review pods; 6 is the scale set's own
  maximum, sized by the node's memory in "The runner side"). `PHY_RUN_PODS`:
  integer 1 to 8, default 4 (the measured shape). Unset means the default. Anything else uses the default and prints one
  warning line in the route job's log.
- `PHY_POD_CAP=0` sends every pull-request and `auto` run to hosted runners: this is the one-step rollback. It needs
  no pull request and no green CI. `workflow_dispatch` with `runner=phy` is explicit: it ignores `PHY_POD_CAP` and the
  pool's load, but its number of shards still comes from `PHY_RUN_PODS`.

### Queued pool jobs, a lost pool and re-runs

`timeout-minutes: 35` on the shard job covers a running job only; it does not count the time a job waits for a
runner, and GitHub's own limit for a queued job is far longer. The route job's health check (5 minutes, `T`) keeps
new runs away from a pool whose jobs are waiting, but a job that is already queued on the pool stays there.

GitHub reports a queued job's `started_at` equal to its `created_at`, not empty, so the scripts decide "started"
from the job's status, never from that field.

The `Pool watchdog` job (hosted, present only in a run whose shards are all on the pool) starts when the `changes` job
is done, because the shard jobs are created then. It looks at the pool shard jobs only, and fails the run with a red
check and the message "re-run with runner=hosted" when a shard has waited more than 15 minutes for a runner, or has
run for more than 40 minutes (the 35 minute shard timeout plus a 5 minute margin). It ends successfully as soon as every pool
shard has finished, so slow hosted jobs neither hold it nor turn a healthy run red; it also ends if no pool shard job
appears within 5 minutes. Its own limit is 60 minutes (15 + 35 + 5). Because the summary job leaves the pool after a
failure, a lost pool no longer leaves the required check pending behind the pool's queue; the run is then re-run as
described below. One window remains: if the shards succeed and the pool is lost in the seconds before the summary
job is assigned a pod, the summary waits in the pool's queue, and an ordinary cancel does not stop it; end that run
with GitHub's force-cancel, then re-run with `runner=hosted`. A watchdog that cannot read the API for ten polls in a row stops without failing the run.

If a run is stuck behind pool shards, "Re-run all jobs" runs the route job again, which now sees the long wait and
sends everything to hosted runners. Do not use "Re-run failed jobs": it reuses the earlier route output, so the
shards go back to the pool.

Only the long test shards, the summary after successful pool shards, and `darwin-kernel` (below) can move to self-hosted runners. `changes`, `route`, the
watchdog, the dashboard, provenance and bridge jobs stay hosted.

### macOS kernel runner routing (`mac-looper`)

`darwin-kernel` (`macOS kernel sandbox tests`) is skipped on pull requests whose changed files stay inside the
non-kernel allowlist in `jobs.changes` (docs, changelog fragments, web/desktop/mobile clients, packaging/deploy assets,
`looper/db/*`, and `looper/agents/v1_domains/*`), and always runs on `workflow_dispatch` and `codex/release-*` pull
requests. When it runs, `route` chooses its runner and writes `darwin_runner` and `darwin_reason`:

- **Default / fallback (`MAC_HOSTED_FALLBACK`).** Defaults to `macos-15-intel` (avoiding GitHub's congested arm64
  `macos-latest` pool). Any repository variable value matching `^macos-[\w.-]+$` overrides the fallback; invalid values
  warn once and fall back to `macos-15-intel`.
- **Self-hosted routing (`mac-looper`).** Controlled by two repository variables:
  - `MAC_RUNNER_CAP`: integer `0..8`, default `0`. When unset or `0`, `darwin-kernel` always uses the hosted fallback
    without querying the API.
  - `MAC_RUNNER_ONLINE`: set to `0` (or `false`) to immediately drain `mac-looper` to the hosted fallback with no code
    change; unset or `1` allows routing when `MAC_RUNNER_CAP >= 1`.
- **Safety and health gates.** Fork pull requests, bot actors (`*[bot]`), events other than `pull_request` and
  `workflow_dispatch`, and `workflow_dispatch` runs with `runner=hosted` always get the hosted fallback. Otherwise
  `phy_route.py` reuses the cached active/recent runs scan from the same `route` step: if any `mac-looper` job in the
  last 30 minutes waited more than 2 minutes (`MAC_UNHEALTHY_WAIT_MIN`) to start or timed out, or if active/queued
  `mac-looper` jobs have reached `MAC_RUNNER_CAP`, or if the API query fails, the job falls back to
  `MAC_HOSTED_FALLBACK`.
- **Preseeded Python 3.11 on `mac-looper`.** `actions/setup-python@v6` unconditionally overwrites `AGENT_TOOLSDIRECTORY`
  and `RUNNER_TOOL_CACHE` to `/Users/runner/hostedtoolcache` on macOS, so `darwin-kernel` skips `actions/setup-python`
  when routed to `mac-looper` and appends the preseeded `Python/3.11.*` binary directory from `runner.tool_cache`
  directly to `$GITHUB_PATH`.

### Rerunning failed tests once (pool shards only)

When a pool shard's pytest run exits with 1 (the session ran to the end and some tests failed), the job reruns only
those tests once (`pytest --last-failed`, same selection and workers) and passes only if every one of them passes the
second time. The rerun runs without `LOOPER_TEST_SHARD`: the last-failed cache already holds only this shard's
failures, and the shard hook would split that small set again and drop most of it. Any other first-run exit code
(interrupted, internal error, collection or usage error, timeout, crash) is never rerun, even when its JUnit file
lists a few failed tests. A rerun also clears only failures that the JUnit file accounts for: the test suite's
runtime-root guard writes its session-level failures to a session report (`PYTEST_LOOPER_SESSION_REPORT`, set on the
pool only) — refusals charged to no test or to another test, which fail the session without a JUnit entry, tests the
guard failed, and xdist workers that went down without handing over their refusals. Any entry there, or a missing or
unreadable report, fails the shard without a rerun. A test that failed or was skipped again, a rerun that did not
cover a failed test, more than 25 failures, less than 3 minutes left before the test deadline, and a first run without
a failed test all fail the shard as before. Hosted shards and the dashboard job (vitest, hosted only) are unchanged.

Tests that failed first and passed on the rerun are listed in the job summary and written to a `flaky-<run id>-<shard>`
artifact (test id, first error line, run URL; kept 14 days). `scripts/ci/flaky_report.py` reads the last 7 days of these
artifacts with the `gh` CLI (read-only) and prints the tests that were rerun-passed at least `--min` times (default 3);
it creates no issue or comment.

### Memory of a pool shard

Each pool shard's database is a Docker service container with two explicit limits, identical for every shard: its
data directory is a tmpfs capped at 10 GB (`--tmpfs /var/lib/postgresql/data:size=10g`) and its memory is limited to
13 GB (`--memory 13g --memory-swap 13g`, no swap). A restart empties the tmpfs, so the pool's durability and vacuum
settings are written into an init script in `/docker-entrypoint-initdb.d/` rather than applied with `ALTER SYSTEM`.
The tmpfs cap is below the memory limit on purpose, so a full tmpfs ends as an out-of-space error from the database
(the tests fail) before the memory limit can be reached by data. A `Report the pool shard's memory use` step prints,
for every pool shard, the job's cgroup limit and peak, the database container's cgroup peak and limit, and the node's
available memory. Read the database's peak from `memory.peak`: it includes the tmpfs, so the tmpfs peak is about
`memory.peak` minus 1 GiB of process memory. The 5-second sampler used for the table below has been removed.

The same step also prints one `memory.stat` line per cgroup (the job and the database container), read once at the
end of the shard (a point-in-time reading, not the peak — the peak stays on the `memory.peak` line), with `anon`,
`file`, `shmem`, `file_mapped`, `file_dirty`, `file_writeback` and the `memory.events` counters `high`, `max`, `oom`
and `oom_kill` (`n/a` when a file is missing). `memory.peak` alone cannot attribute the bytes: it counts reclaimable
page cache (`file`) and tmpfs pages (`shmem`) together with process memory, so a container can sit at its peak with
`oom_kill` 0. Read `anon` for what the database's processes actually hold, and add `shmem` on top for the tmpfs data.
In `memory.events`, `max` > 0 with `oom_kill` 0 means the cgroup reached its limit and the kernel reclaimed memory
without killing a process; a non-zero `oom_kill` is the hard failure. Every read falls back to `n/a` and every report
command is guarded with `|| true`, and the step stays `if: always()`, so the report never fails the job.

Measured on this branch's head, four shards of a 4-way split at `-n 12` (one run, pool shards 2, 3 and 4 of 4). A
later full run in foolzzz/looper#2139 peaked higher (data directory up to 9.6 GB, database `memory.peak` up to
10.7 GB); size by those numbers:

| | shard 2/4 | shard 3/4 | shard 4/4 |
|---|---|---|---|
| database tmpfs, peak used (5 s samples) | 7.0 GB | 7.6 GB | 7.2 GB |
| database container cgroup, memory peak | 8.7 GB | 9.5 GB | 9.0 GB |
| job (pod) cgroup, memory peak | 11.9 GB | 11.1 GB | 11.0 GB |
| job cgroup limit / OOM kills | 16 GiB / 0 | 16 GiB / 0 | 16 GiB / 0 |

- A second run (12 GB cap) read, per shard: tmpfs peak 6.3 to 6.7 GB, database container peak 7.9 to 8.4 GB, job peak
  10.7 to 12.3 GB, no OOM kills, node available memory 111 to 134 GB at the end of the shards.
- A first run with a 6 GB cap hit the cap (out-of-space errors in the database, then crash recovery and hundreds of
  failures in the shards that were read): the database's peak is well above the 2 to 4 GB seen at the end of
  earlier runs, which were end-of-run readings. Why the peak is that high was not investigated. Size by the peak,
  not by the end value.
- Whose quota it counts against. Before the explicit limit, the database container's cgroup had no memory limit
  (`memory.max` was `max`), so its tmpfs and memory were **not** bound by the pod's 16 GiB and counted against the node.
  The job's own processes are bound by the pod quota; its peak includes page cache. With `--memory 13g` the database
  container is bounded by its own limit. It is separate from the job container's 16 GiB and, since the runner-side
  change below, inside the pod's Docker container (15 GiB).
- Until the runner-side change in "The runner side", the database container was not part of the pod at all: the
  pod's Docker daemon shared the node's cgroup namespace and created its containers under the node's root cgroup, so
  Kubernetes did not see their memory (it reported the Docker container at 0 while the database used about 1 GiB).
  Now the database container is a child of the pod's Docker container and counts against that container's 15 GiB
  limit and the pod's resource requests.
- Measured on the pool with the limits in place (a probe run on this branch, since removed): the container's
  `memory.max` read 13958643712 bytes (13 GiB) and `memory.current` 63 MB when empty. **The tmpfs is counted inside
  that container's memory**: with the tmpfs filled to its cap (writing 11 GB stopped with out-of-space at 10 GiB,
  `df` showing 10240 of 10240 MB used), `memory.current` read 10.78 GB, of which `shmem` (the tmpfs pages) was
  10.75 GB, and `memory.events` showed no `oom` and no `max` events. Then a process that allocates without limit
  inside the container was killed at the limit (exit 137, `memory.events`: `max` 37, `oom` 1, `oom_kill` 1, Docker's
  `OOMKilled=true`), the container kept running and the database still answered a query. So at the limit the
  kernel killed that process inside the container's own cgroup, not something on the node. Which process it picks
  when the database itself is the biggest consumer was not tested; with a full tmpfs plus data in memory the limit
  can only be reached by about 3 GB of process memory, and the database peaks measured in #2139 (up to 10.7 GB with
  the tmpfs included) leave about 2 GB of headroom to the limit.
- The pod's Docker container (15 GiB) holds the database container and the Docker daemon. Read on two pool shards in
  flight: dockerd and containerd peaked at 0.8 GiB, and the Docker container at 10.7 GiB with the database at 9.9 GiB.
  So the database's 13 GiB cap plus the daemon fit with about 1.2 GiB to spare; a database limit above 13 GiB needs
  the Docker container's limit raised first.
- Node budget. With the peaks in #2139 a pod costs up to about 10.7 GB for the database and 11 to 13 GB for the job.
  It requests 22 GiB (job 8, Docker 14), less than the job's peak: the requests rely on the pods' peaks not
  coinciding, the choice made in #2139 until the test-side fix lowers the database. The node has about 188 GiB
  allocatable and its other workloads request about 35 GiB, so 6 pods fit: the scale set's maximum and the default
  `PHY_POD_CAP` are 6. The job figure includes reclaimable cache. Under the earlier cap, two runs of four pods
  (8 pods) were measured with at least 54 GB available at the lowest point.
- `review-tests` pods are counted in `PHY_POD_CAP` (they are `phy-looper` jobs), but a dispatch of that workflow is
  never refused, so they can add pods on top of the cap. Measured on one run (185 tests from four files, 29 s): the job
  cgroup peak was 4.6 GB and the database container's peak 1.5 GB (its database is on the disk, not a tmpfs; it now
  has the shards' 13 GiB memory limit), about 6 GB against about 21 GB for a pull-request shard. A 40-minute review run
  read 10.9 GB as the database container cgroup's `memory.peak` (its data on disk; how much of that was reclaimable
  page cache was not measured). The figure depends on the selected
  tests; a long DB-heavy selection was not measured. Under the cap of 6, one pool run (4 pods) leaves room for 2 review
  pods, and for 1 between its last shard and its summary job, which holds a reserved pod then. A third review run at the same time, or an explicit `runner=phy` dispatch, waits for a pod, and a pool job
  that waits more than 5 minutes makes the route send later runs hosted. So keep at most two review runs going while
  a pull-request run is on the pool. A review pod requests the same 22 GiB as a shard although it used about 6 GB.
- If the **node** runs out of memory (other workloads share it) the kernel's OOM killer picks a process by its score;
  which one it would pick here (a database server, a test worker, or another pod's process) was not tested and is not
  stated. The two limits exist to make our own job fail first and clearly. What is verified is
  the failure of a full tmpfs: the database returns out-of-space errors, tests fail, and the job ends with failures
  instead of hanging.

## The runner side

The scale set's own configuration lives with the cluster, not in this repository. What it provides, as of
foolzzz/looper#2139:

- **Runner image.** The stock `actions-runner` image plus `postgresql-client-16`, `make`, `LANG=C.UTF-8`, and
  Python 3.11 and Node 24 in `/opt/hostedtoolcache` (`AGENT_TOOLSDIRECTORY`), where `actions/setup-python` and
  `actions/setup-node` find them without a download. It is built by hand outside the pool and pulled from a registry
  in the pool's cluster; the pool never builds its own image, so a broken image cannot stop the pool from being fixed.
  A workflow that needs another Python or Node version still downloads it.
- **Docker in the pod.** The pod's Docker daemon runs in its own cgroup namespace, so service containers count against
  the Docker container's limit (15 GiB, request 14 GiB: the database's 13 GiB cap plus the daemon). Its image store is
  a separate volume of at most 40 GiB on the node's disk; that bounds its size, not its disk IO, which it still
  shares with every pod on the node.
- **Image cache.** The Docker daemon pulls Docker Hub images through a pull-through cache in the cluster, which fetches
  from Google's Docker Hub mirror on a miss. Only Docker Hub names go through it: `postgres:16` does,
  `mirror.gcr.io/library/postgres:16` does not. `POOL_POSTGRES_IMAGE` overrides the pool's database image, for
  example to that mirror name if the cache is down.
- **Size.** A pod requests 22 GiB (8 GiB for the job, 14 GiB for Docker). The node has about 188 GiB allocatable and
  its other workloads request about 35 GiB, so it fits 6 pods with some headroom: the scale set's maximum is 6, and
  `PHY_POD_CAP` defaults to it. More pods need more memory on the node.

## Who can run code on the pool

This repository requires approval for all outside contributors' workflow runs; that setting is the boundary (in
Actions, General, "Fork pull request workflows from outside collaborators"). Keep it on that choice for as long as
any workflow can use the pool, and review the pull request before approving a run for it.

Everything in this repository only sets scheduling policy. A pull request runs the workflow files and scripts it
carries, so a fork pull request that edits `runs-on` or `scripts/ci/phy_route.py` is not constrained by the route
job, the dispatch-only triggers or the input checks. Those keep our own workflows' runs in the right place; they do
not stop a fork pull request that brings its own workflow. Approvers should look closely at runs whose changes touch
`.github/` or `scripts/ci/` before approving them.

## Security

- No `pull_request_target`. No job that can run on the pool references `secrets.*`; the default `GITHUB_TOKEN` is
  read-only (`contents: read`, plus `actions: read` for the route and watchdog jobs, which are hosted).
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
  and the tests that wait for those processes time out. The pool's runner image therefore keeps Python 3.11 under
  `/opt/hostedtoolcache` and sets `AGENT_TOOLSDIRECTORY` to it; the workflow sets the same value for the job (the
  value hosted images already use) and runs `env -u LD_LIBRARY_PATH python -c ...` right after setup-python so a
  regression fails in seconds instead of as a shard timeout.
- **pytest worker count.** Pods report the whole node's CPU count; the real limit is the cgroup `cpu.max`.
  `phy_route.py workers` derives `-n` from it. Hosted runners keep `-n auto`.
- **PostgreSQL storage and durability.** Each test builds its own schema, and with the data on the shared disk the
  eight databases saturated it (see "What was measured"). On the pool only, the throwaway service database keeps its
  data on a tmpfs and runs with `fsync`, `synchronous_commit` and `full_page_writes` off and `max_wal_size` 1 GB.
  This is safe because the database lives and dies with the job; hosted shards keep the defaults. A tmpfs is empty
  after `docker restart`, which the lock-capacity step needs, so on the pool the settings (`max_locks_per_transaction`
  1024 included) are written into a script in `/docker-entrypoint-initdb.d/` of the container; the entrypoint runs
  it when it initializes the new cluster. The step then waits over TCP for the final server (during initialization
  only a temporary server answers, on the socket) and fails unless `max_locks_per_transaction` is 1024.
- **Locale and `make`.** The stock runner image sets no `LANG` and has no `make`: a test that compares the child
  process environment sees a locale variable the interpreter adds, and two eval tests call `make`. The pool's runner
  image sets `LANG=C.UTF-8` and has `make`; hosted shards are unchanged.
- **Preinstalled.** The pool's runner image has Python 3.11, Node 24 and `postgresql-client-16`, so pool jobs install
  none of them; hosted jobs still install the PostgreSQL client.
