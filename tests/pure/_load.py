"""Load the integration's pure modules without importing Home Assistant."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType

_PACKAGE = Path(__file__).resolve().parents[2] / "custom_components" / "rockcore"


def load(name: str) -> ModuleType:
    """Import ``custom_components/rockcore/<name>.py`` as a standalone module."""
    module_name = f"rockcore_pure_{name}"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, _PACKAGE / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module
