### Added

- **GHCR release image**: release jobs publish a multi-arch Docker image to GHCR after an anonymous-pull gate; a one-time bootstrap workflow publishes only `ghcr.io/foolzzz/looper:bootstrap-<run id>`.

### Changed

- **Docker base image updates**: Dependabot opens at most one weekly pull request for the Docker base image.

### Fixed

- **Image publication provenance**: a recorded image is accepted only for one full git ref, so a branch and a tag that share a short name are different sources. A dispatch from the default branch may reuse a tag only while that tag still points at the recorded commit. The mutable tag is left in place when the candidate is already the newest image it names, and the job that can move it logs in only after a fresh read still says to move.
