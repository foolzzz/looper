### Fixed

- Follow a GitHub pagination link only when it is the same releases or artifact collection (same owner and repository, or the same numeric repository id once that id has been seen) or the same container package (same owner, package type and package name). Container package version pages are followed. A link with another host, userinfo, a non-canonical path, or a different repository or package is refused, and the error names the link and the reason.
