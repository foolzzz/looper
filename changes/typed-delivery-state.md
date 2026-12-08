### Fixed

- A task whose body was not delivered is no longer marked complete. A long body is now sent to the user in at most 10 parts; beyond that, the first 10 parts go out plus a pointer to the task page.
