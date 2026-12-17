### Added

- Solidified built-in `manager` as the default Front-Desk Secretary (`前台秘书`) across backend and web UI, with a one-click `Work` chat switcher to talk directly with any active back-office Digital Employee or return to the secretary.
- Added `POST /api/v1/digital_employees/split_to_backoffice` (`digital_employees.split_to_backoffice`) and a collapsible migration tool on the built-in secretary's configuration panel to atomically split domain playbooks, templates, chat bindings, routing rules, triggers, watches, and active ledger items into a dedicated back-office Digital Employee.
- Partitioned the Digital Employee Center roster into `前台接待 · 内置` (Front-Desk · Built-in) and `后台数字员工` (Back-Office Digital Employees).
