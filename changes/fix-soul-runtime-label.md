### Fixed

- **Clean runtime and profile ID labels in Digital Employee `SOUL.md` assembly**: Extract `AgentProfile.id` and `RuntimeSpec.name` instead of formatting the `RuntimeSpec` dataclass repr in `POST /api/v1/digital_employees/soul_assembly`.
