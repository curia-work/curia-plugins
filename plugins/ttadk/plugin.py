"""Curia plugin: ttadk multi-account pool management & agent adapter.

Exposes `curia plugin ttadk <subcommand>` commands that delegate to the bundled
`bin/ttadk-pool` failover proxy and account manager.
"""
import os
import subprocess
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
TTADK_POOL_BIN = PLUGIN_DIR / "bin" / "ttadk-pool"

SUBCOMMANDS = (
    "status",
    "list",
    "start",
    "stop",
    "serve",
    "use",
    "reset",
    "order",
    "probe",
    "import-current",
    "login",
    "remove",
)


def _run_pool(argv):
    if not TTADK_POOL_BIN.is_file():
        sys.exit(f"ttadk plugin: missing bundled executable {TTADK_POOL_BIN}")
    cmd = [sys.executable, str(TTADK_POOL_BIN), *argv]
    rc = subprocess.call(cmd, env=os.environ.copy())
    if rc != 0:
        sys.exit(rc)


def _make_handler(subcmd):
    def _handler(argv):
        _run_pool([subcmd, *argv])
    return _handler


def register(cs):
    return {
        "commands": {subcmd: _make_handler(subcmd) for subcmd in SUBCOMMANDS},
    }
