### Fixed

- A task whose body was not delivered is no longer marked complete. A long body is now sent to the user in at most 10 parts; beyond that, the first 10 parts go out plus a pointer to the task page. The Planner's final-summary guidance asks what the task produced, how to use it, the evidence, and what is left open. The stored field name stays `delivered`. Code writes the delivery claim from the typed delivery state.
