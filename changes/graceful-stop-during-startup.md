### Fixed

- **Stop gracefully during start-up** ([#2190](https://github.com/foolzzz/looper/pull/2190)). `looper serve` handles SIGINT and SIGTERM before it starts channels or opens the normal HTTP listener. A signal interrupts start-up and runs the regular bounded shutdown, including keeper handover in turns-drain mode. On restart, Lark and Telegram resume interrupted replies and task notices from the remaining text parts and cards. An uninterrupted start retains its existing service and replay order.
