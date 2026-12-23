### Fixed

- **Employee-mode coordinator wake failure recovery**: automatically retry failed automated coordinator wakes (such as `worker_completed`, `worker_failed`, `review_approved`, `server_restart`, `restart`, and `start_over`) whenever no live worker is actively running, preserve full-requirement delivery across restart retries, include `looper_task_finish` reminders on `coordinator_retry` wakes, reset retry counters on successful coordinator turns or worker starts, and settle tasks as `failed` once retries are exhausted so tasks no longer hang indefinitely in `executing`.
