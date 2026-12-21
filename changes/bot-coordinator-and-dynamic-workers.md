### Changed

- **Unified two-tier `Bot` (Coordinator) + dynamic `Worker` + `Connector` model (`web/` and active coordinator prompts):**
  - Converged persistent coordinator naming across the Dashboard, Workbench, Bots Hub, and active coordinator contracts (`LIVE_WORKERS_CONTRACT`, `DELEGATION_CONTRACT`) onto **`Bot` / `Bots`** (retiring "Digital Employee / 数字员工"), with the built-in default user-facing coordinator Bot named **`秘书`** (`Secretary`), and added `#bots` route alias support alongside `#employee`.
  - Renamed external IM channel configuration labels in Settings → Channels (`Add a ... connector`, `Bot` selector) to clarify that Lark/Telegram channels are Connectors attached to a Bot rather than bots themselves.

### Removed

- **Retired standalone "Resident Specialists / 常驻专岗" UI entry points:**
  - Removed the separate `Specialists / 常驻专岗` sidebar section in Work, the `Promote to Specialist / 沉淀为常驻专岗` button in `LiveWorkerPanel`, and the `Specialists` tab on Project pages so Workers stay scoped dynamically under their coordinating Bot and Task.
