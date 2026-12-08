### Changed

- **From v2.15.68 a release is cut on `release/vX.Y.Z`.** The tag is on that branch. A fix found during the release lands on `main` first and is cherry-picked onto the release branch. The release branch is merged back into `main` with a merge commit the same day, so a later checkout upgrade can fast-forward. v2.15.67 keeps the previous procedure.
