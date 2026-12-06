# Outbound card recovery

One outbound card moves through the states below. The answer that carries it,
the plain-text fallback, and an explicitly refused send are part of the same
machine. Web answers do not journal card units; a stop after a Web send is
covered by `test_a_message_sent_as_the_loop_stopped_is_not_sent_again_after_a_restart`
and is not a row here.

Eighteen states. Each state names three stops: a graceful stop
(`MessageBus.shutdown`), cancellation of the outbound task, and `kill -9`.
That is 54 stop points. The last table lists 18 outcomes with no test.
Seventeen of those are among the 54. The other is a second outcome of state
9's kill: the outbound gate is on, the outbox row is already `sent`, and the
journal unit is not marked. A test whose restart mode is `crash` and which waits
for queued journal writes proves a crash after those writes landed. A test
that copies the runtime directory while a lock is held proves a kill at that
wait. Neither test kills the process inside `os.replace`.

Commit points, in the order a card reaches them:

- The sent-with-cards file (`MessageJournal.stage_sent_with_cards`) is the
  commit for "the answer was accepted and these card units are owed". The
  whole stage-and-apply task is shielded and is part of the set shutdown
  waits for before it takes the journal lock.
- Card lines and the answer's delivered mark are written under that lock.
  Missing cards go into the journal in one replace (`_append_complete`), so
  this apply does not leave a torn line. A torn line left by an older append
  is removed only when an intent still owes a card, and only before the
  journal is validated (`repair_partial_card_append`, called from `_start`
  before `transition`, from `apply_sent_with_cards`, and from `shutdown`).
- On a Telegram replay, and on the ungated plain-text fallback, the
  card-accepted file (`stage_card_accepted`) is the commit for "the platform
  already has this card". That write is shielded. The following journal-lock
  wait is cancellable. Shutdown and the next start copy the file onto the
  journal line before replay (`apply_card_accepted`).
- A first send of a card uses `settle_soon`. The id counts as delivered in
  memory at once; the delivered-file write is queued. A graceful shutdown
  drops the journal line from that in-memory set. A kill before the write
  lands does not.
- A gated send's outbox row is its own commit. `sent` and `uncertain` are not
  sent again. An explicit rejection is the only failure that becomes pending
  again, and the new deadline is written in that same update.

| State | What is durable | Graceful stop | Cancellation | kill -9 | Duplicate or loss | Proof |
| --- | --- | --- | --- | --- | --- | --- |
| 1. Answer queued, platform not called | Journal line of the answer. It is not in the delivered file. No card units. | Restart sends the answer once. | Same. The outbound loop subscribes with `settle=False`, so a cancel before the send leaves the line. | Same. | Neither. Nothing was accepted. | `test_a_message_handed_on_unsettled_replays_until_it_is_settled` (the same `settle=False` contract the channel loop uses). |
| 2. Platform call in flight, result not stored | Same as state 1, unless a gated attempt has stored `first_possible_at`. | If the call had not been accepted, restart sends once. If it had been accepted and nothing was stored, see the untested table. | Same. The cancel lands in the platform await. | Same. | No duplicate when the call was not accepted. Accepted crash window when it was accepted and not stored: an ungated send has no idempotency key. | Not-yet-accepted: `test_a_stop_in_an_answers_follow_ups_does_not_send_it_again` (`card-follow-up-suspends`) and `test_a_stop_between_cards_resends_only_the_one_that_did_not_go_out`. Gated, after the attempt is stored: `test_a_telegram_send_that_may_have_gone_is_uncertain_and_never_sent_again`. The accept-but-not-stored gap is untested. |
| 3. Answer text accepted, sent-with-cards file not durable | The answer is on the platform. The intent file is not. Cards are not in the journal. The answer is not marked delivered. | Shutdown waits for the shielded stage task, so the rename finishes and the task continues into state 4. | The caller's cancel does not cancel that task. | The intent is absent. Restart sends the answer text again. | kill -9: duplicate of an ungated answer text. A gated answer whose outbox row is already `sent` is not handed to the platform again. No card loss, because the cards were not sent. | No test pauses inside the rename. State 4 is tested after the file exists. kill -9 is an accepted crash window. |
| 4. Intent file durable, journal apply not finished | The intent names the answer and every card unit. The journal may still lack the card lines. A torn trailing line is repaired only when the intent still owes a card. | Shutdown waits for the apply, then compacts delivered lines. Restart sends cards that are not marked, and does not send the answer. | The apply task is shielded. The test cancels the outbound loop while the journal lock is held, then shuts down. | The copied runtime keeps the intent. The next start applies it before replay. | Neither a duplicate of the answer nor a lost card. | `test_a_stop_while_the_journal_lock_is_held_still_replays_the_missing_card` (graceful, and crash by copying the runtime). Both Lark and Telegram. |
| 5. Torn trailing journal line, and an intent still owes a card | Complete lines, plus a partial last line with no newline. The intent file. | Startup repairs before validation, then writes every missing card in one replace. Shutdown calls the same repair before compact. | A cancel cannot produce this file: the current apply is one replace. A file already torn is repaired on start. | This is the file an older per-line append could leave. | The owed cards are queued. A card already present as a complete line is not appended again. | `test_a_partial_second_card_still_reaches_the_outbound_queue`. A tail that is already valid JSON keeps its missing newline; that branch has no separate test. |
| 6. Torn or corrupt line, and no intent owes a card | The journal bytes, unchanged. | Start raises. Shutdown of a bus that never started does not rewrite the file. | Same. | Same. | The queue does not open. The bytes are not deleted. | `test_a_torn_journal_line_without_an_intent_still_refuses_replay`. A corrupt line that already ends in a newline is also refused: `test_corrupt_entries_refuse_replay_and_compaction`. |
| 7. Answer marked, card units in the journal, chat record not written | Delivered mark of the answer. One complete journal line per card. The chat row may be absent. | Restart sends each unmarked card once. The answer text stays on the platform. | The test cancels the loop inside the chat-record write. | The commit finished before that write, so a kill leaves the same journal. | The user already has the answer. The card is sent on restart. The chat row may be missing until a later record. | `test_a_stop_during_the_chat_record_still_replays_the_missing_card` (graceful and crash after the journal writes). Lark and Telegram. |
| 8. Card send not accepted yet | Answer marked. This card's journal line exists and is unmarked. No acceptance file. Earlier cards that reached `settle_soon` are marked in memory. | Restart sends this card and later unmarked cards. | The test cancels inside the card send, before success is recorded. | Same durable files as the crash mode of that test, which waits until queued journal writes have landed. | The answer is not sent again. The card is not lost. | `test_a_stop_in_an_answers_follow_ups_does_not_send_it_again`, `test_a_stop_between_cards_resends_only_the_one_that_did_not_go_out`, `test_a_failed_card_is_delivered_once_after_a_restart`. |
| 9. Ungated first send accepted, delivered file not durable | The platform has the card. `settle_soon` has added the id in memory, or has not been called yet if the kill lands first. There is no acceptance file on this path. | Shutdown waits for the queued mark and compacts from the in-memory set. Restart does not send the card. | The test cancels during button binding, which is after `settle_soon` returned. | A kill before the delivered file is synced leaves the unit unmarked. | Graceful: neither. kill -9 before the sync: duplicate. Ungated transport has no idempotency key (`telegram.py` `post_card`). A gated first send whose outbox row is already `sent` is not handed to the platform again; that kill has no combined test. | Graceful, and a crash after the write landed: `test_an_ungated_telegram_card_marked_before_binding_is_not_sent_again`. The kill before the sync, and the gated kill before the journal mark, are in the untested table. |
| 10. Telegram replay or text fallback accepted, acceptance file not durable | The platform has the card or the fallback text. The card-accepted file is not renamed into place. The journal line has no `accepted` evidence. | Shutdown waits for the shielded stage, then copies the file onto the line. | The caller's cancel does not cancel the stage. | The file is absent. Restart sends the card again. The text fallback is attempted again when the card post fails and the gate is off. | kill -9: duplicate. The gate is off on this path, so there is no idempotency key. | No test pauses inside the rename. State 11 is tested once the file exists. kill -9 is an accepted crash window. |
| 11. Acceptance file durable, journal line not updated | `card-accepted/<hash>.json` with the message id and the external id. The journal line may still lack `accepted`. | Shutdown applies the file before compact, before a replay can send. | The lock wait is cancellable. The file stays. The test cancels the loop at that wait. | The copied runtime includes the file. The next start applies it before the undelivered scan. | Neither. The platform already showed the card, or the fallback text. | `test_a_stop_while_telegram_acceptance_waits_on_the_journal_lock_does_not_resend`. Graceful and crash, card and plain text. |
| 12. Journal line has acceptance, bind or the missing-card clear is open | The journal line's `card_follow_up.accepted`. The unit is not yet in the delivered file. | Restart binds again if needed, clears the missing-card bit, and does not send. | The test stops inside binding. | A kill after the line replace leaves the evidence. A kill during that replace still has the acceptance file (state 11). | The user keeps the one card they already received. The missing-card count clears on the next start. | `test_a_replayed_telegram_card_stopped_while_binding_still_clears_the_missing_bit` (graceful, and crash after journal writes). |
| 13. Card marked delivered, status line not closed | Answer and card are marked delivered. The status line is not a journaled message. | Restart does not send the answer or the card. The closing edit may not have run. | The test cancels inside the status edit. | The marks are on disk in the crash mode of that test. The status line is still not journaled. | The messages stay. An open status line can remain. That is not a second copy and not a lost card. | `test_a_stop_in_an_answers_follow_ups_does_not_send_it_again` (`status-finish-suspends`), graceful and crash. That case has no cards; a card-bearing answer calls the same finish after each card has reached `settle_soon` (state 8 and state 9). |
| 14. Lark card unit stored with `reply_in_thread` | The flag is on the journaled unit. The in-memory thread cache is not. | Restart reads the flag on the unit. | Same. | Same, once the unit line is durable (state 4 or state 7). | The card and its text fallback go to the thread the unit recorded. A warm cache does not move them. | `test_a_lark_card_uses_the_thread_flag_stored_on_it_when_the_chat_is_cached` (card and text, flag true and false). `test_a_lark_card_replay_keeps_the_thread_it_was_answered_in`. |
| 15. Explicit rejection, same body, reopen not finished | Outbox row `failed` / `rejected`, or the reopened `pending` row if the update committed. `created_at` moves only in that update. | The waiter is cancelled. One update leaves either the refused row or a pending row with a new deadline. | Same. | Same. The statement is atomic. | The refused body was not delivered. A pending row is sent once, on the same key. A `sent` row is not reopened. | After the update commits: `test_reopening_an_expired_rejection_sends_once_on_the_same_key`. A stop during the update is not injected. |
| 16. Explicit rejection, new body, replace not finished | Same, except the update also stores the new body, resets attempts, and clears `terminal_at`, and only while the row is still `failed` / `rejected` and the body differs. | Same atomic choice: old refused row, or pending with the new body and a new `created_at`. | Same. | Same. | The old body was refused. The new body is sent once inside a new deadline. `sent`, `uncertain`, and `failed` with another class keep their body and `created_at`. | After the update commits: `test_replacing_an_expired_rejected_body_refreshes_the_deadline`. A stop during the update is not injected. |
| 17. Outbox row `sent`, `uncertain`, or `failed` without an explicit rejection | That row, including its original `created_at` and body. | The send returns the stored receipt. The platform is not called. | Same. | Same. The row is already committed. | A sent row is the message the user has. An uncertain row is not sent again, so a message the platform never stored would stay missing; that is the existing uncertain rule. | `test_a_rejected_card_is_retried_while_sent_and_uncertain_rows_stay_deduped`, and the kept rows in the reopen and replace tests. |
| 18. Lark card call returned, unit not marked | The platform has the card. The unit line has the idempotency key and the thread flag, and is not delivered. Lark does not write a card-accepted file. | The next await is after `settle_sent`, which marks the id in memory before the chat-record write. | A cancel cannot land between the return and that mark: there is no await there. | The unit is still unmarked. Restart calls the card with the same key and the stored thread flag. | kill -9 can duplicate if the platform does not treat that key as exactly-once. The thread flag is not lost. | The key on replay is `test_a_stop_between_cards_resends_only_the_one_that_did_not_go_out` (Lark). The kill between return and `settle_sent` is an accepted crash window. |

## Stop points with no test

| State | Stop | Why it has no test |
| --- | --- | --- |
| 2. Platform accepted the call, and nothing in the journal or the outbox records it | Graceful stop | Accepted crash window. An ungated send has no idempotency key. A gated send that has not stored `first_possible_at` is the same window. Once that column is stored, the uncertain-row test applies. |
| 2. Same | Cancellation | Same window. The cancel lands in the platform await. |
| 2. Same | kill -9 | Same window. |
| 3. Answer accepted, intent rename not finished | Graceful stop | Not injected. The stage task is shielded, and shutdown waits for it. The state after the file exists is state 4. |
| 3. Same | Cancellation | Not injected. The caller's cancel does not cancel the stage task. |
| 3. Same | kill -9 | Accepted crash window. Ungated answer text can be sent again. |
| 9. Ungated first send accepted, delivered file not synced | kill -9 | Accepted crash window. `settle_soon` is memory-only until the delivered file is synced. The graceful stop during binding is tested. |
| 10. Acceptance rename not finished | Graceful stop | Not injected. Shutdown waits for the shielded stage. State 11 is tested after the file exists. |
| 10. Same | Cancellation | Not injected. The stage task is shielded. |
| 10. Same | kill -9 | Accepted crash window. The gate is off, so a second send is a second message. |
| 15. Reopen update in flight | Graceful stop | Not injected. One update: the refused row, or a pending row with a new deadline. |
| 15. Same | Cancellation | Same. |
| 15. Same | kill -9 | Same. |
| 16. Replace update in flight | Graceful stop | Not injected. One update: the refused row, or a pending row with the new body and a new deadline. Other states are not updated. |
| 16. Same | Cancellation | Same. |
| 16. Same | kill -9 | Same. |
| 18. Lark card returned, unit not marked | kill -9 | Accepted crash window. Cancellation has no await to land on before `settle_sent`. The replay uses the key and the thread flag stored on the unit. |
| 9. Gated first send, outbox row already `sent`, journal unit not marked | kill -9 | No test runs both. The outbox returns the stored sent receipt without a platform call (`test_a_rejected_card_is_retried_while_sent_and_uncertain_rows_stay_deduped`). The replay uses the key on the unit. |
