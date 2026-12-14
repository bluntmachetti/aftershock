"""Extension subcommands for the ``aftershock`` CLI.

Each module in this package owns one command group and exposes
``register(sub) -> dict[str, Handler]``: it adds its argparse subparsers and
returns ``{command_name: handler}``, where a handler takes the parsed
``argparse.Namespace`` and returns a process exit code. ``cli.main`` calls
:func:`register_commands` once and dispatches any command found in the returned
mapping, so a new command group never edits the core dispatch chain.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from importlib import import_module
from typing import Any

Handler = Callable[[argparse.Namespace], int]

# Module names under ``aftershock.commands``, in registration order.
COMMAND_MODULES: tuple[str, ...] = (
    "reanalyze", "verify_evidence", "sim", "preflight", "replay", "study", "export_evidence",
    "live_pilot",
)


def register_commands(sub: Any) -> dict[str, Handler]:
    """Register every extension command group on ``sub`` and return the handlers."""
    handlers: dict[str, Handler] = {}
    for name in COMMAND_MODULES:
        module = import_module(f"aftershock.commands.{name}")
        for command, handler in module.register(sub).items():
            if command in handlers:
                raise ValueError(f"duplicate extension command {command!r}")
            handlers[command] = handler
    return handlers
