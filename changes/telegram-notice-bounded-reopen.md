### Fixed

- **Telegram notice parts that failed before send**: when outbound delivery is on, a notice part the platform never accepted is kept in the journal and reopened at most three times after its outbox retries are exhausted. The reopen count is stored on the outbox row. Accepted parts and parts with an unknown outcome are not sent again. After the third reopen the part stays failed and appears in Needs you (notice delivery). An exhausted answer is still not resent. Installations that leave outbound delivery off are unchanged.
