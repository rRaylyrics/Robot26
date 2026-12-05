"""Compatibility import for SDK/simulator entry points using the shared runtime."""
import sys
from pathlib import Path

# Installed adapters put this file beside their existing gRPC server. The
# source checkout keeps the shared package outside all platform-specific SDKs.
for root in (Path(__file__).resolve().parents[1] / "adapter", Path("/opt/xr-system0")):
    if root.is_dir() and str(root) not in sys.path:
        sys.path.insert(0, str(root))
from xr_system0 import add_descriptor_service

__all__ = ["add_descriptor_service"]
