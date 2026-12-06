# Reopening an explicitly rejected send

An outbox row the platform explicitly refused was never delivered. Trying it again uses the same row and the same idempotency key. One update leaves either the refused row, or a pending row with a new delivery deadline. A kill during that update is not injected. The statement is atomic, so a pending row cannot keep the deadline that already expired. The next start sends that pending row once only while the new delivery deadline still holds. After the deadline the start does not call the platform: the row becomes failed/transient and its error is `delivery deadline expired`.

This document owns stage 1 only: states 15, 16 and 17 below. State 7 is a failed body that is settled with nothing shown to the user; see #2199. State 14 is a Lark route that prefers a cached parent or chat over the stored route; see #2200. Neither is implemented here.

Graceful stop (G) is `Outbox.stop` on a scanner that is already running, after the update has committed and before the platform is called, followed by a new outbox whose start sends the pending row. Cancellation (C) cancels the send task in that same gap and does not stop the outbox. The scanner that was already running delivers the committed row, with no further send. Kill (K) is process death during the update.

## Cells

| State | Stop | Evidence |
| --- | --- | --- |
| 15 | G | `test_reopen_graceful_stop_sends_the_refused_body_once` |
| 15 | C | `test_reopen_cancel_sends_the_refused_body_once` |
| 15 | K | known-limit: A kill during the single reopen update leaves either the original refusal or a pending row with the same key and a new deadline. The platform has not been called. A kill before the update commits leaves that refusal on the row. The next start sends the pending row once only within the delivery deadline. When that start is later, the row becomes failed/transient and the error is delivery deadline expired. The operator sees that failed row and its error. The platform is not called. |
| 16 | G | `test_replace_graceful_stop_sends_the_new_body_once` |
| 16 | C | `test_replace_cancel_sends_the_new_body_once` |
| 16 | K | known-limit: A kill during the single replace update leaves either the refused row and its old body, or a pending row with the new body, the same key and a new deadline. The platform has not been called. A kill before the update commits leaves that refusal and the old body. The next start sends the pending row once only within the delivery deadline. When that start is later, the row becomes failed/transient and the error is delivery deadline expired. The operator sees that failed row and its error. The platform is not called. |
| 17 | G | `test_sent_row_graceful_stop_does_not_send_again` |
| 17 | C | `test_uncertain_row_cancel_does_not_send_again` |
| 17 | K | `test_terminal_rows_survive_process_exit` |

State 15 is the same body. State 16 is a different body. State 17 is a sent row, an uncertain row, or a failure that is not an explicit rejection: the update does not touch it, and the platform is not called.

## Stage plan

The rest of the outbound card machine is split so each later pull request merges on its own. This stage does not change those cells.

Stage 1, this document. Cells 15, 16 and 17, each G, C and K. Files: `looper/db/channel_outbox.py`, `looper/agents/channels/outbound.py`, this document, `tests/test_outbound_rejection_reopen.py`. Depends on nothing.

The three other fixes that were already verified on the previous branch do not fit in this stage:

- Repairing a torn card line (state 5) needs the intent file and the card-unit journal. Those are not on main. Landing them also changes states 3, 4 and 6, and the repair as written drops an unrelated torn tail (missing stop 12).
- Recording a Telegram acceptance before the journal lock (state 11) is an ordering change inside card replay. That path is not on main. It shares the bus with states 4, 8, 9, 10 and 12 and with missing stops 2, 11 and 13.
- The stored Lark thread flag is part of state 14. The cell stays wrong when the cached parent or chat differs from the card. Issue #2200 owns it. This series does not implement it.

Stage 2. A claimed outbox row that has not touched the platform. State 2 G, C and K, and missing stops 3 and 4, each G, C and K. A sending row with no attempt timestamp returns to pending and is sent once. A graceful stop or a cancel after the attempt timestamp but before the transport is entered sends once. A kill after that timestamp is a visible uncertain for Telegram, and a keyed retry for Lark while the key window holds. That kill is the in-flight boundary: the platform may already have accepted the call and the response has not come back. Before the attempt timestamp the platform has not been called, and that earlier window stays in this stage too. Files: `looper/db/channel_outbox.py` (`recover`), `looper/agents/channels/outbound.py`. Depends on nothing. Review after stage 1. Merge order is independent.

Stage 3. Journal intent and one atomic card-line replace. States 3, 4, 5 and 6, each G, C and K. Missing stop 1, each G, C and K: an intent write that fails leaves the parent replayable. Missing stop 12, K only: a torn tail that is not the owed card is kept, and start still refuses the journal. The repair removes a trailing partial line only when an intent owes that card. State 7 is not this stage; see #2199. Files: `looper/agents/bus.py` and the journal tests. Depends on nothing.

Stage 4. Telegram card acceptance. States 8, 9, 10, 11 and 12, each G, C and K. Missing stops 2, 5, 8 and 11, each G, C and K, for the Telegram path. Missing stop 13, K only: the status edit starts while the card's delivered mark is still queued. Missing stop 6's Telegram half (a pause between two card sends) is here; the Lark half is stage 5. State 7 stays see #2199: a failed body is not settled by this stage. Files: `looper/agents/channels/telegram.py`, `looper/agents/bus.py`, `looper/agents/channels/chat_history.py`. Depends on stage 3. A gated Telegram recovery before the transport is entered also depends on stage 2's semantics for a claimed row.

Stage 5. Lark card units, not the route-versus-cache cell. State 18, each G, C and K. Missing stops 6 (Lark half), 7, 8 (Lark half) and 9, each G, C and K. State 14 stays see #2200. Files: `looper/agents/channels/lark.py`, `looper/agents/channels/card_followups.py`. Depends on stage 3. Does not depend on stage 4.

Stage 6. The outbox insert or read-back fails and the send falls through to the direct gateway. Missing stop 10, each G, C and K. A failed insert does not call the platform without a row that later stops can see, and it does not report success from an unrecorded send. Files: `looper/agents/channels/outbound.py`. Depends on nothing.

State 1 is the unsettled answer replay already on main. No stage in this series changes it.
