### Added

- **GHCR release image**: release jobs publish a multi-arch Docker image to GHCR after an anonymous-pull gate; a one-time bootstrap workflow publishes only `ghcr.io/foolzzz/looper:bootstrap-<run id>`.

### Changed

- **Docker base image updates**: Dependabot opens at most one weekly pull request for the Docker base image.
