### Fixed

- Release publishing now uses the Actions actor and token to request a GHCR push token before assigning the version tag. Token exchange failures and denied manifest writes show guidance for their respective errors.
