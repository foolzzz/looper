### Fixed

- When enforcement is on, Cost Guard caps its failed terminal write queue and pauses retries briefly after a database outage. Scheduler ticks refresh history after reconciliation or a day rollover. The operator API reports the number of queued writes.
