### Fixed

- Hold channel writes during startup until both stop-signal handlers are installed. Journal replay can then send messages without the startup window where an early stop could cause a duplicate on restart.
