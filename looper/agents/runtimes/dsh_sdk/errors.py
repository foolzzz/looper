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


class ProcessFailed(SdkError):
    """The session process exited or closed stdout before the turn finished."""

    code = "process_failed"


class SessionExists(SdkError):
    """This manager already has a live process for that session id."""

    code = "session_exists"


class NodeLaunchRefused(SdkError):
    """The sdk process cannot take the heap cap on its node command line.

    Raised when ``node`` is not on the service PATH, or the dsh executable is
    not a Node script. The transport does not put the cap in the environment.
    """

    code = "node_launch_refused"


class LeaseLost(SdkError):
    """The control plane no longer holds (or cannot confirm) its lease: no new sdk session starts.

    A session that is already running is not touched here; the fence that follows a lost lease ends every
    recorded process, and a session that is merely uncertain keeps running until the lease is confirmed or lost.
    """

    code = "lease_lost"
