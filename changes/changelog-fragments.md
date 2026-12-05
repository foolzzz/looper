### Internal

- **Changelog fragments, one file per pull request**: each pull request adds a Markdown file under `changes/` instead of editing `CHANGELOG.md`; the release step assembles every fragment and the remaining `Unreleased` entries into the new version section, and a pull-request check asks for a fragment when code under `looper/` or `web/src/` changes. Tooling, tests and documentation only; no runtime behaviour change.
