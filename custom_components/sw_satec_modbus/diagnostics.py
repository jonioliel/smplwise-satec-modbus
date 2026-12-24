"""Provide on-demand, site-safe SATEC gateway polling diagnostics."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Export measured cadence and gateway utilization without site credentials."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is None:
        return {"polling_available": False}
    return {"polling_available": True, **runtime.poll_diagnostics()}
