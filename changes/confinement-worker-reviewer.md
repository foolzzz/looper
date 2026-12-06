### Added

- Worker and Reviewer subprocesses use OS process confinement when enabled by an operator. The run record shows the confinement decision, including project exemptions and launch refusals.
- Enforced confinement refuses hosted Pi and DSH runs unless the project has an explicit exemption.
