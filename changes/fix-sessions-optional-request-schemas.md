### Fixed

- Fixed `/api/v1/sessions/list`, `/api/v1/sessions/get`, and `/api/v1/sessions/create` request schemas to declare optional parameters (`required=[]`) so callers do not need to pass every filter or creation field.
