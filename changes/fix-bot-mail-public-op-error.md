### Fixed

- **Bot Mail tool error conversion**: fixed `looper.agents.ops.bot_mail._rethrow_op_error` to read `str(exc)` (and preserve `field`) instead of the nonexistent `exc.message` attribute when rethrowing `PublicOpError` as `OpError` (for example, when replying to a closed Bot Mail thread).
