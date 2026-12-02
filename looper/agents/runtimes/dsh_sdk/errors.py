"""Typed failures of the DSH stdio transport. None of them is a model error."""

from __future__ import annotations


class SdkError(Exception):
    """A transport or lifecycle failure, with a stable ``code``."""

    code = "sdk_error"


class ProtocolViolation(SdkError):
    """Stdout carried a line that is not one JSON-RPC frame. The process is ended."""

    code = "protocol_violation"


class NotSupportedYet(SdkError):
    """A later layer owns this. This layer answers the caller and does nothing else."""

    code = "not_supported_yet"


class CeilingExceeded(SdkError):
    """Starting another session would pass the concurrency ceiling."""

    code = "ceiling_exceeded"


class ProcessFailed(SdkError):
    """The session process exited or closed stdout before the turn finished."""

    code = "process_failed"


class SessionExists(SdkError):
    """This manager already has a live process for that session id."""

    code = "session_exists"
