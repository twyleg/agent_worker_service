"""Standalone agent worker service."""
from agent_worker_service._version import get_versions

__version__ = get_versions()["version"]
del get_versions
API_VERSION = "v1"
