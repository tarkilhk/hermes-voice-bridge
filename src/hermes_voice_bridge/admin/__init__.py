"""Protected local admin backend: fail-closed auth, device registry, diagnostics, and routes."""

from __future__ import annotations

from hermes_voice_bridge.admin.auth import ADMIN_COOKIE_NAME, AdminAuthManager
from hermes_voice_bridge.admin.registry import (
    CLOUD_MIC_LABELS,
    CloudMicState,
    DeviceRecord,
    DeviceRegistry,
    DeviceState,
)

__all__ = [
    "ADMIN_COOKIE_NAME",
    "AdminAuthManager",
    "CLOUD_MIC_LABELS",
    "CloudMicState",
    "DeviceRecord",
    "DeviceRegistry",
    "DeviceState",
]
