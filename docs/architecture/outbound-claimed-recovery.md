# Recovering a claimed send that never reached the platform

An outbox row in `sending` has been claimed by a worker. The attempt timestamp (`first_possible_at`) is written only once that worker is about to call the platform. Until then the platform has not been contacted.

This document owns stage 2 only: state 2, and missing stops 3 and 4. State 7 is a failed body that is settled with nothing shown to the user; see #2199. State 14 is a Lark route that prefers a cached parent or chat over the stored route; see #2200. Neither is implemented here. Cells 3 and 4 in the table are those missing stops, not states 3 and 4.

Graceful stop (G) is `Outbox.stop` while the worker is in the gap, then a new outbox. Cancellation (C) cancels that worker and does not stop the outbox first. A delivery task cancelled before its coroutine starts never reaches that handler: the scanner, still running, releases the claim and sends the row. A cancel after the transport has accepted the call does not release it. Kill (K) is process death at the checkpoint: a running outbox is dropped without `stop` or cancel handlers, and the next `Outbox.start` runs `recover`. No test injects a real kill.

A claim with no attempt timestamp returns to `pending` and is sent once, for G, C and K. A graceful stop or a cancel after the timestamp, but before the platform call, also sends once: that timestamp is not evidence, and it is cleared when this attempt wrote it. A kill after the timestamp leaves Telegram `uncertain` (the dashboard counts it; the row is not sent again). Lark retries the same idempotency key while the one-hour key window still holds. A timestamp exactly one hour old, or older, becomes `uncertain`. An older timestamp from a previous attempt is kept, so a later kill still sees it.

## Cells

| Cell | Stop | Evidence |
| --- | --- | --- |
| 2 | G | `test_state2_graceful_stop_sends_the_claimed_body_once` |
| 2 | C | `test_state2_cancel_sends_the_claimed_body_once` |
| 2 | K | `test_state2_kill_sends_once_when_no_attempt_was_stored` |
| 3 | G | `test_stop3_graceful_stop_returns_the_claim_and_sends_once` |
| 3 | C | `test_stop3_cancel_returns_the_claim_and_sends_once` |
| 3 | K | `test_stop3_kill_returns_an_unattempted_claim_to_pending` |
| 4 | G | `test_stop4_graceful_stop_sends_once_before_the_platform` |
| 4 | C | `test_stop4_cancel_sends_once_before_the_platform` |
| 4 | K | `test_stop4_kill_is_uncertain_for_telegram_and_keyed_for_lark` |

Cell 2 is state 2, a claimed row whose platform call has not started. Cell 3 is missing stop 3: the claim is committed and `first_possible_at` is not. Cell 4 is missing stop 4: `first_possible_at` is committed and the platform call has not started. Cell 4 K is the kill after that timestamp. Telegram has no platform key, so the row stays `uncertain` with `terminal_at` set. Lark sends once more on the same key inside the key window.

## Stage plan

The rest of the outbound card machine is split so each pull request merges on its own. This stage does not change those cells.

Stage 1. An explicitly refused row, reopened or replaced, gets a new delivery deadline in that same update. Cells 15, 16 and 17, each G, C and K. Files: `looper/db/channel_outbox.py`, `looper/agents/channels/outbound.py`, `docs/architecture/outbound-rejection-reopen.md`, `tests/test_outbound_rejection_reopen.py`. Depends on nothing. This stage does not include that update.

The three other fixes that were already verified on the previous branch do not fit in stage 1:

- Repairing a torn card line (state 5) needs the intent file and the card-unit journal. Those are not on main. Landing them also changes states 3, 4 and 6, and the repair as written drops an unrelated torn tail (missing stop 12).
- Recording a Telegram acceptance before the journal lock (state 11) is an ordering change inside card replay. That path is not on main. It shares the bus with states 4, 8, 9, 10 and 12 and with missing stops 2, 11 and 13.
- The stored Lark thread flag is part of state 14. The cell stays wrong when the cached parent or chat differs from the card. Issue #2200 owns it. This series does not implement it.

Stage 2, this document. A claimed outbox row that has not touched the platform. State 2 G, C and K, and missing stops 3 and 4, each G, C and K. A sending row with no attempt timestamp returns to pending and is sent once. A graceful stop or a cancel after the attempt timestamp but before the transport is entered sends once. A kill after that timestamp is a visible uncertain for Telegram, and a keyed retry for Lark while the key window holds. Files: `looper/db/channel_outbox.py` (`recover`), `looper/agents/channels/outbound.py`, this document, `tests/test_outbound_claimed_recovery.py`. Depends on nothing. Merge order with stage 1 is independent.

Stage 3. Journal intent and one atomic card-line replace. States 3, 4, 5 and 6, each G, C and K. Missing stop 1, each G, C and K: an intent write that fails leaves the parent replayable. Missing stop 12, K only: a torn tail that is not the owed card is kept, and start still refuses the journal. The repair removes a trailing partial line only when an intent owes that card. State 7 is not this stage; see #2199. Files: `looper/agents/bus.py` and the journal tests. Depends on nothing.

Stage 4. Telegram card acceptance. States 8, 9, 10, 11 and 12, each G, C and K. Missing stops 2, 5, 8 and 11, each G, C and K, for the Telegram path. Missing stop 13, K only: the status edit starts while the card's delivered mark is still queued. Missing stop 6's Telegram half (a pause between two card sends) is here; the Lark half is stage 5. State 7 stays see #2199: a failed body is not settled by this stage. Files: `looper/agents/channels/telegram.py`, `looper/agents/bus.py`, `looper/agents/channels/chat_history.py`. Depends on stage 3.

Stage 5. Lark card units, not the route-versus-cache cell. State 18, each G, C and K. Missing stops 6 (Lark half), 7, 8 (Lark half) and 9, each G, C and K. State 14 stays see #2200. Files: `looper/agents/channels/lark.py`, `looper/agents/channels/card_followups.py`. Depends on stage 3. Does not depend on stage 4.

Stage 6. The outbox insert or read-back fails and the send falls through to the direct gateway. Missing stop 10, each G, C and K. A failed insert does not call the platform without a row that later stops can see, and it does not report success from an unrecorded send. Files: `looper/agents/channels/outbound.py`. Depends on nothing.

State 1 is the unsettled answer replay already on main. No stage in this series changes it.
