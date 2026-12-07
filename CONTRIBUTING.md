# Contributing To Looper

Thank you for helping. Bug reports with clear reproduction steps, fixes,
documentation and reviews are all welcome. Please follow the
[Code of Conduct](CODE_OF_CONDUCT.md).

This repository is the Looper agent system (`looper serve` and its dashboard).
[docs/architecture/agent-system.md](docs/architecture/agent-system.md)
describes how it works, and
[the development plan](docs/plans/2026-10-13-long-horizon-agent-context.zh-CN.md)
lists what is in progress and the open todos. Agents working here also follow
[AGENTS.md](AGENTS.md).

## Set Up

You need Python 3.11+, [uv](https://docs.astral.sh/uv/), Node.js 22+ for the
dashboard, PostgreSQL and the Claude CLI.

```bash
uv sync --extra test
cd web && npm ci && npm run build && cd ..
LOOPER_DATABASE_URL=postgresql://localhost:5432/<your database> uv run looper serve --port 8800
```

## Test

```bash
uv run --extra test python -m pytest -n auto
```

The PostgreSQL tests run only when `LOOPER_TEST_DATABASE_URL` points at a
disposable database; they create and drop their own schemas. CI runs the same
command against a PostgreSQL service on every pull request. Which tests a
change needs is described in section 1 of the development plan.

PR agent tests use eight shards balanced by the recorded seconds in
`tests/shard_durations.json`. A file heavier than 300 seconds is split into
consecutive chunks of its collected tests, and those chunks can land on
different shards; every other file stays whole. Chunk boundaries follow the
per-test seconds in `tests/shard_test_durations.json`. A collected test that
is not in that map uses the file's median per-test time. xdist work stealing
within each shard lets idle workers take queued cases from busy workers. New
files use their item count times the median seconds per item of the collected,
recorded files. CI uploads each shard's JUnit report (including setup and
teardown) for seven days, even when tests fail.

Shard selection happens at collection time. When pytest runs under xdist, the
controller process collects the whole tree once (without the shard variables
applying to that planning collection), computes each node id's shard with the
same weights as above, and hands the plan to every worker through
`pytest_configure_node`. A worker then uses `pytest_ignore_collect` to skip
files its shard never owns before they are imported, so each worker imports
only its own shard's test files instead of all ~1500; a file split across
shards is still imported and its foreign tests are deselected. The assignment
of every test is identical to collecting everything and deselecting
afterwards; a non-xdist run (or a worker without a plan) keeps that older
path. After a completed run, refresh the committed weights with an
authenticated `gh`:

```bash
python scripts/refresh_shard_durations.py RUN_ID
```

`tests/test_upgrade_kept_runs_serve_db.py` registers a job in your real
per-user launchd domain, so it runs only with `LOOPER_TEST_LAUNCHD=1`. Tests
that start keeper processes record them, and the next pytest session reaps
what an aborted run left behind (`tests/leak_guard.py`).

The dashboard's tests (`web/src/**/*.test.tsx`, run by Vitest) render
components without a browser; run them with `cd web && npm test`. CI runs
them on every pull request too.

## Pull Requests

- Work on a branch, keep the pull request to one purpose, and leave unrelated
  formatting and refactors out.
- Describe the pull request with **Goal**, **Changes** and **Validation**,
  and list any behavior change explicitly. The
  [template](.github/PULL_REQUEST_TEMPLATE.md) has the outline.
- Validate on the real path: besides the tests, run `looper serve` against a
  disposable database for backend changes. Check UI changes in a browser
  and attach screenshots.
- When you change a recommended prompt, a contract or the injection order,
  attach the real-mode prompt eval comparison
  ([evals/README.md](evals/README.md)).
- A change to the first screen of `README.md` or `README.zh-CN.md` needs the
  maintainer's approval of a preview before it is committed.
- Keep the repository public-safe. Do not commit or paste credentials, local
  paths, raw logs, runtime state or private context.

The maintainer, [@foolzzz](https://github.com/foolzzz), reviews and merges.

## Security

Report a vulnerability privately as described in
[SECURITY.md](.github/SECURITY.md), not in a public issue.

## License

Looper is licensed under the [Apache License 2.0](LICENSE). Unless you state
otherwise, contributions are submitted under the same terms, without a
copyright assignment or a contributor license agreement. Upstream LoopX
releases through v0.4.7 were MIT-licensed; see [NOTICE](NOTICE) and
[LICENSE-MIT](LICENSE-MIT).
