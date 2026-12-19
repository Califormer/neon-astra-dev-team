"""PyPI-installable namespace package for neon-astra-dev-team."""

from __future__ import annotations

try:
    from ._scripts.na_core.version import SCHEMA_VERSION, VERSION as __version__
except ImportError:
    from scripts.na_core.version import SCHEMA_VERSION, VERSION as __version__

__all__ = ["SCHEMA_VERSION", "__version__"]
