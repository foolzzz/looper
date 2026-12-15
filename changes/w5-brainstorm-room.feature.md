### Added

- **Multi-Model Brainstorm Room (`多模型脑暴圆桌`)**: added database migration `2740` (`brainstorm_rooms`, `brainstorm_messages`), RFC 0001-compliant brainstorm engine (`looper/agents/brainstorm.py`), operator-only `/api/v1/brainstorm/*` endpoints, and the Work header `<WorkBrainstormModal />` workspace supporting 2–4 configured Agent Profile seats, blind parallel Round 1 proposals, Round 2 cross-critique, `@seat` / `@all` follow-ups bounded by hop and USD budget caps, Moderator consensus synthesis, confined ERD file export under `<work_dir>/docs/`, and 1-click governed task conversion.
