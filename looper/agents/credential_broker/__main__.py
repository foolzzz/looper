"""Standalone entrypoint for the Host Credential Broker process.

Follows the same strict import boundary as ``looper.agents.keeper``: never
imports business ``tiers/`` modules so it can stay alive across control-plane
restarts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from .server import HostCredentialBrokerServer


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m looper.agents.credential_broker",
        description="Run the Looper Host Credential Broker proxy.",
    )
    parser.add_argument(
        "--runtime-root",
        required=True,
        help="Looper runtime root directory (stores .local/broker/broker.sock and broker.json).",
    )
    parser.add_argument(
        "--listen-mode",
        choices=("both", "uds", "loopback"),
        default="both",
        help="Transport listener mode (default: both).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Loopback HTTP port (0 = ephemeral port on 127.0.0.1).",
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    server = HostCredentialBrokerServer(
        Path(args.runtime_root),
        listen_mode=args.listen_mode,
        port=args.port,
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    status = await server.start()
    print(json.dumps(status, ensure_ascii=False), flush=True)
    try:
        await stop_event.wait()
    finally:
        await server.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = _build_parser().parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
