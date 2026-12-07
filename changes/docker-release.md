### Added

- **GHCR release image**: release jobs publish a multi-arch Docker image to GHCR after an anonymous-pull gate, starting with v2.15.66. v2.15.64 and v2.15.65 stay wheel-only. A one-time bootstrap workflow publishes only `ghcr.io/foolzzz/looper:bootstrap-<run id>`.

### Changed

- **Docker base image updates**: Dependabot opens at most one weekly pull request for the Docker base image.

### Fixed

- **Image publication provenance**: a recorded image is accepted only for one full git ref, so a branch and a tag that share a short name are different sources. The publication record stores the run's full execution ref, event, workflow and commit, and a later move of the default branch does not drop that record. A dispatch from the default branch may reuse a tag only while that tag still points at the recorded commit. An existing record is refused when the target ref does not exist. The first move-or-keep plan comes from a packages-read job. The mutable tag is left in place when the candidate is already the newest image it names, and the job that can move it logs in only after a fresh read still says to move.
- **Installed runtime gate on image releases**: an image release requires the same successful Installed runtime tests run as a wheel release, after the tag checks and before the release body, the image build, and publication.
