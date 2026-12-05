"""Shared entity identity, service device info, and coordinator bindings."""

from typing import override

from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import PlannerConfigEntry, PlannerCoordinator


class PlannerEntity(Entity):
    """Group entities under the entry's service using HA entity naming."""

    _attr_has_entity_name = True

    def _set_identity(
        self, entry: PlannerConfigEntry, description: EntityDescription
    ) -> None:
        self.entity_description = description
        self._attr_translation_key = description.key
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = entry.runtime_data.device_info


class PlannerCoordinatorEntity(CoordinatorEntity[PlannerCoordinator], PlannerEntity):
    """Share planner coordinator binding, service identity, and availability."""

    def __init__(
        self,
        entry: PlannerConfigEntry,
        description: EntityDescription,
    ) -> None:
        """Bind the planner coordinator and assign service registry identity."""
        super().__init__(entry.runtime_data)
        self._set_identity(entry, description)


class PlannerMarketEntity(PlannerEntity):
    """Track live market prices independently of dispatch solves."""

    _attr_should_poll = False

    def __init__(
        self,
        entry: PlannerConfigEntry,
        description: EntityDescription,
    ) -> None:
        """Subscribe to market price updates and share the entry's service."""
        self._coordinator = entry.runtime_data
        self._set_identity(entry, description)

    @override
    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._coordinator.market_signal, self.async_write_ha_state
            )
        )

    @property
    @override
    def available(self) -> bool:
        return self._coordinator.market is not None

    async def async_update(self) -> None:
        """Handle explicit homeassistant.update_entity calls via the main coordinator."""
        if not self.enabled:
            return
        await self._coordinator.async_request_refresh()
