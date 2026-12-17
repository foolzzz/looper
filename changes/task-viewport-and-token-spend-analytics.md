### Added

- **Workbench task viewport space recovery**: merged the project label inline next to the task link, made step-agent session pills single-row horizontally scrollable, collapsed resolved user gates by default behind a compact toggle pill, and bounded the fixed status header height with internal scrolling.
- **Project & task token and budget spend analytics**: added `POST /api/v1/costs/analytics` (`loopercli cost-analytics`) and a bilingual Token & Budget Spend Analytics view across Workbench Overview, Project `Usage & Spend` tab, and Settings → Cost with time-range presets/custom dates, project rollups (with Manager/Unassigned reconciliation), task-level token/spend drill-down, and task budget utilization meters.
