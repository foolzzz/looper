### Changed

- **Low-latency room delivery and preemptible wakes**: lowered `ROOM_BATCH_SECONDS` from 30s to 50ms (`0.05s`) with preemptible coordinator wake timers, reduced `ADDRESSED_INTERVAL_SEC` from 10s to 50ms and `REMINDER_INTERVAL_SEC` from 60s to 5s, promoted `to=["all"]` `interface` broadcasts to urgent push (`RoomDelivery.is_urgent`) with slow-retry preemption, and added `RoomService` extension hooks (`live_workers_provider`, `live_worker_pool`) for live worker rooms.
