### Fixed

- **A channel stop no longer leaves a sent outbound message undelivered** ([#2165](https://github.com/foolzzz/looper/pull/2165)): the Lark, Telegram and Web outbound loops mark a message delivered only after its send finishes, and the mark lands in memory with no await after the send returned (its journal write is queued and awaited by the bus shutdown), so a stop cannot fall between the send and the mark and a restart never replays (and re-sends) an answer that already went out. Previously the mark ran after the subscription's `yield` and could be cancelled together with the loop.
