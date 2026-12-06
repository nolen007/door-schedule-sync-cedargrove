"""Standalone fake UniFi Access developer API for local demos."""

from .server import DEFAULT_TOKEN, DEFAULT_PORT, demo_controller, serve

__all__ = ["DEFAULT_TOKEN", "DEFAULT_PORT", "demo_controller", "serve"]
