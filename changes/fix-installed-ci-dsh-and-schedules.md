### Internal

- **Schedule browser tests**: Wait for deep-link navigation to the newly created schedule URL before reloading in `tests/test_schedule_manager_browser.py` and `tests/test_schedule_template_browser.py` so the editable `Owner` select on the Create form does not short-circuit the post-create wait.
