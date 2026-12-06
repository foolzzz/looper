### Fixed

- **Retrying a send the platform explicitly refused starts a new delivery deadline** ([#2203](https://github.com/foolzzz/looper/pull/2203)): The same outbox row is used again, with the same idempotency key. A new body and the same body both leave the refused state in one update, and that update sets the deadline. A sent row, an uncertain row, or a failure that was not an explicit refusal is left unchanged. Callers that do not ask for the retry keep the previous behavior, except that replacing a refused body uses the same update and therefore the same new deadline.
