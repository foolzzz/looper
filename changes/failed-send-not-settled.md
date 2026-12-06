### Fixed

- Failed Lark and Telegram answers now retry when safe, including with the outbound outbox disabled. Failed answers, including failed card text fallbacks, stay unsettled. Terminal failures stop replay before sending again and appear in Needs you and on the chat status line. Telegram sends with an unknown outcome are shown as uncertain and are never resent.
