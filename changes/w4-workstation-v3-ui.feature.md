### Changed

- **Workstation V3 — Attention-First UI, Full Module Collapsibility & Unified Digital Employee Sessions**:
  - Retired the legacy "管家" label and multi-manager roster in Work in favor of a single unified **数字员工** session list (`会话`), with an icon-only `+` button and `N` shortcut for starting a new session and the full-width "新建任务" button removed from the Work list.
  - Merged `Tasks`, `Ledger 账本`, and `Schedules` into compact top Work tabs (`会话 | 任务 | 账本 | 定时`) while preserving `#tasks`, `#ledger`, `#schedules`, and `#projects/<id>` hash deep links, and moved `项目` (with its `+` project dialog) into the Work left pane.
  - Added drag-resizable global sidebar width (`168px`–`300px`, persisted in `looper.sidebar.width`) and a `48px` single-column icon-only rail (`⌘B` / `Ctrl+B` or drag `< 112px`), defaulting to the `48px` rail on Work pages unless explicitly expanded.
  - Made every Work module independently collapsible with `localStorage` persistence (`looper.work.leftCollapsed` with `⌘\`, left pane sections `会话`/`项目`/`进行中`/`最近完成`, right `WorkAttention` and `任务详情` hidden by default, and all task detail cards wrapped in collapsible summary sections).
  - Streamlined Work conversation toolbars to crisp icon-only buttons, refined the chat canvas to centered editorial prose with a soft neutral user pill and floating `rounded-2xl` composer card, and updated the desktop shell to land directly on `#work` with a quiet titlebar pill gated on waiting user gates.
