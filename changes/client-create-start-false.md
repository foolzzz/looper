### Fixed

- **An API client's task creation accepts `start: false`** ([#2161](https://github.com/foolzzz/looper/pull/2161)): the client write policy treated the explicit boolean `start: false` as an operator-only field and refused the call, although a client-created task never starts in the creation call, so it is the same as omitting the field. It is now normalized away as a no-op and the task is created ready; `start: true` and any non-boolean `start` value stay refused, and no other field is loosened. Operators are unaffected.
