"""OpenCode adapter facade."""
from apps.api.services.comparison.adapters import OpenCodeAdapter, ToolBridge, create_adapter
from apps.api.services.comparison.core import Config

__all__ = ["Config", "OpenCodeAdapter", "ToolBridge", "create_adapter"]
