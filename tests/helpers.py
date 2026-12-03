"""Shared helpers for the test suite.

Neither deliverable is an installable package: ``vpn`` deliberately has no
``.py`` extension because it is the CLI entry point, and ``tray.py`` is run as
a script. So load them by path instead of inventing packaging metadata just to
make tests importable.
"""

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_vpn():
    """Import the extensionless ``vpn`` script as a module (cached)."""
    name = "vpn_under_test"
    if name in sys.modules:
        return sys.modules[name]
    path = ROOT / "vpn"
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    sys.modules[name] = module
    return module


def load_tray():
    """Import ``tray.py`` as a module (cached)."""
    if "tray" in sys.modules:
        return sys.modules["tray"]
    import tray  # noqa: F401  (imported for its side effect: populate sys.modules)
    return sys.modules["tray"]


def has(*modules):
    """True when every named third-party module can be imported."""
    for mod in modules:
        try:
            if importlib.util.find_spec(mod) is None:
                return False
        except (ImportError, ValueError):
            return False
    return True


def write_script(path, exit_code=0):
    """Create an executable stand-in for an interpreter, used to probe
    ``_can_run_tray`` without depending on the machine's real pythons."""
    path = Path(path)
    path.write_text("#!/bin/sh\nexit {}\n".format(exit_code))
    path.chmod(0o755)
    return path
