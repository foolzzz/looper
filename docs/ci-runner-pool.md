# CI: the self-hosted runner pool

The agent test shards of `python-tests.yml` can run on a self-hosted runner scale set labelled `phy-looper`.
The pool starts one ephemeral pod per job (destroyed afterwards) and runs at most 16 pods at once. It adds
concurrency next to GitHub-hosted runners; it is never the only place a check can run.

## Routing

The `route` job runs on a hosted runner, so it works when the pool is down. It prints the `{shard, runner}`
matrix that `agent-system` uses (`scripts/ci/phy_route.py`).

- Pull requests from forks: hosted, always. The route job makes no API call for them.
- Events other than `pull_request` and `workflow_dispatch`: hosted.
- `workflow_dispatch` input `runner`: `hosted`, `phy` (all shards on the pool), or `auto` (the default).
- `auto` and same-repository pull requests: the pool takes at most 3 shards of one run, and never more than 3 jobs
  at once in total (`POOL_CAP`, `QUOTA` in `scripts/ci/phy_route.py`); the rest of the shards stay hosted. The count
  is the `phy-looper` jobs queued or running in this repository's active runs (read with the default read-only
  token; the runners API is not used). The cap exists because the pods share one node and the database containers
  are not limited by the pod quota: with all 8 shards of a run on the pool, each shard took about 2.6 times as long
  as a lone one and some timed out, so the pool is only faster than a hosted runner while it runs about 3 shards.
  Two runs that read the count at the same moment can both take their 3 shards; that is accepted.
- The pool counts as unhealthy, and every shard goes hosted, when a `phy-looper` job created in the last 30 minutes
  waited more than 5 minutes to start, or when the count query fails.
- A job already queued on the pool cannot be moved. If pool shards wait too long, cancel the run and dispatch it
  again with `runner=hosted`.

Only the long test shards can move. `changes`, `route`, the dashboard, provenance and bridge jobs stay hosted.

## Security

- No `pull_request_target`. No job that can run on the pool references `secrets.*`; the default `GITHUB_TOKEN` is
  read-only (`contents: read`, plus `actions: read` for the route job only).
- `scripts/ci/check_phy_workflows.py` parses the workflows and fails when a pool-capable job uses secrets or a
  broader token. `release.yml` and `installed-tests.yml` do not use the pool; nothing built on the pool is released.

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
