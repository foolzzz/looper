### Fixed

- **Employee task start/stop `NameError`** (#2606): import `timezone` in `looper/agents/projects.py` so broadcasting employee task activity and recording task stop/cancel timestamps no longer raise `NameError: name 'timezone' is not defined` and block coordinator wakeup.
