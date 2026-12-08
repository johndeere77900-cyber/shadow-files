"""
Shadow Files multi-channel content platform.

This package extends the existing Shadow Files documentary pipeline
(``app/``, ``database/``, ``shadow_core/``) with the central
multi-channel platform foundation:

- channel registry and channel-isolated workspaces
- versioned platform database migrations
- durable job queue and worker coordination
- offline research library, trend, strategy and scripting engines
- native production studio (timeline, narration, render, thumbnails, QC)
- publishing gate, YouTube adapter and analytics retention
- functional operator dashboard and CLI

The existing documentary pipeline modules are imported where useful
but are never replaced or rewritten by this package.
"""

from shadow_platform.version import __version__

__all__ = ["__version__"]
