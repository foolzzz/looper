"""Browser and desktop computer-use support.

The ``browser.*`` switches live in this package and stay off unless stored as
the lowercase string ``"true"``. Importing the package does not listen, bind
a socket, start a process, or register a tool. Callers that have not turned
the capability on do not reach the desktop modules, and an installation that
leaves the switches off sees no behavior change.
"""
