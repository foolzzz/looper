### Added

- **Web Workbench UI for Async Bot Mail and Multi-Bot Group Rooms**: added lazy-loaded `BotMailDrawer` and `BotGroupRoomPanel` drawers, typed `/api/v1/bot_mail/*` and `/api/v1/bot_rooms/*` client helpers with `bot_mail.updated` and `bot_room.message` SSE subscriptions, `@Bot` autocomplete in group rooms, graceful feature-flag degradation on disabled/older servers, and clickable `bot_mail_thread` / `bot_group_room` linkage badges in `WorkItemsDrawer`.
