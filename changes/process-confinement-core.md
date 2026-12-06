### Added

- Operators can read and store a global process-confinement mode and a per-project exemption with a reason. The mode defaults to off, so current runs are unchanged. The engine can build a macOS Seatbelt or Linux bubblewrap policy that would refuse reads of the runtime root and outbound connections to the configured database port. The Seatbelt policy lets setuid `ps` run outside the sandbox so a confined process can still identify processes. Nothing launches under that policy yet.
