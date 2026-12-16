### Fixed

- **Channel outage monitor false positives on journal replay**: Mark short-circuited replays of already-recorded terminal answer delivery failures (`attempted=False`) and pending outbox receipts so `ChannelAdapter.record_envelope_delivery` does not report a fresh channel outage after a server restart.
