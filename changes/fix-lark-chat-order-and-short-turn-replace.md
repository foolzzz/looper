### Fixed

- **Lark per-chat FIFO ingress ordering**: serialize inbound Lark event handling per `chat_id` so text messages or follow-up attachments sent after a slow attachment download publish in arrival order, while keeping other chats and `/stop` commands non-blocking.
- **Lark short-turn status bubble replacement**: limit in-place status bubble replacement to short normal single-bubble replies (`< 15s`) with no intervening chat messages, and finish the status message in place without recalling/deleting it for longer turns, intervening chat activity, cards, or multi-part replies.
- **Lark reconnect catch-up coalescing**: coalesce overlapping reconnect catch-up triggers into at most one running pass plus one pending follow-up pass at the earliest boundary instead of stacking unbounded tasks.
