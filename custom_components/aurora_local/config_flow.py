"""Config and options flows: find the heat pump's Wi-Fi module by searching the
network or by IP address, and confirm it is talking. Searching and probing only
connect and listen; nothing is ever sent to the module."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import network
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    CONF_MIGRATE_FROM,
    CONF_NOTIFY,
    CONF_RAW_LOG,
    CONF_RETENTION_DAYS,
    CONF_SCAN,
    DEFAULT_NOTIFY,
    DEFAULT_PORT,
    DEFAULT_RAW_LOG,
    DEFAULT_RETENTION_DAYS,
    DEFAULT_SCAN,
    DOMAIN,
)
from .legacy import legacy_entries
from .pyauroralocal import AdlarState, find_module, network_candidates, probe, scan, subnet_candidates

_LOGGER = logging.getLogger(__name__)

TITLE = "Adlar Castra heat pump"
SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.All(int, vol.Range(min=1, max=65535)),
    }
)
CONF_MODE = "address_mode"
MODE_AUTO = "auto"
MODE_MANUAL = "manual"


async def _probe(user_input: dict[str, Any], errors: dict[str, str]) -> AdlarState | None:
    """Probe the module; on failure fill `errors` and return None."""
    try:
        return await probe(user_input[CONF_HOST], user_input[CONF_PORT])
    except TimeoutError:
        errors["base"] = "no_data"
    except OSError:  # includes ConnectionError
        errors["base"] = "cannot_connect"
    return None


async def _search_hosts(hass: HomeAssistant, near: str | None = None) -> list[str]:
    """Addresses on every IPv4 network Home Assistant is on (each limited to
    1,022 addresses), plus the /24 around `near` (the last known address)."""
    hosts: list[str] = []
    for adapter in await network.async_get_adapters(hass):
        if not adapter["enabled"]:
            continue
        for ip in adapter["ipv4"]:
            hosts += network_candidates(ip["address"], ip["network_prefix"])
    if near:
        hosts += subnet_candidates(near)
    return list(dict.fromkeys(hosts))  # unique, in order


class AdlarConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 2  # 2: notifications and automatic subnet search are opt-in

    def __init__(self) -> None:
        self._scan_task: asyncio.Task[dict[str, str]] | None = None
        self._found: dict[str, str] = {}  # host -> device key

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AdlarOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        options = ["discover", "manual"]
        if legacy_entries(self.hass):
            options.insert(0, "migrate")
        return self.async_show_menu(step_id="user", menu_options=options)

    async def _async_scan(self) -> dict[str, str]:
        hosts = await _search_hosts(self.hass)
        _LOGGER.debug("Searching %d addresses for heat pump modules", len(hosts))
        return await scan(hosts, DEFAULT_PORT) if hosts else {}

    async def async_step_discover(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Search the network (progress screen; takes up to ~2 minutes)."""
        if self._scan_task is None:
            self._scan_task = self.hass.async_create_task(self._async_scan())
        if not self._scan_task.done():
            return self.async_show_progress(step_id="discover", progress_action="scan",
                                            progress_task=self._scan_task)
        try:
            self._found = self._scan_task.result()
        except Exception:  # a failed search counts as "nothing found"
            _LOGGER.warning("Network search for the heat pump failed", exc_info=True)
            self._found = {}
        self._scan_task = None
        return self.async_show_progress_done(next_step_id="pick")

    async def async_step_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        configured = self._async_current_ids(include_ignore=False)
        new = {h: k for h, k in sorted(self._found.items()) if k not in configured}
        if user_input is not None and user_input.get(CONF_HOST) in new:
            host = user_input[CONF_HOST]
            await self.async_set_unique_id(new[host])
            data = {CONF_HOST: host, CONF_PORT: DEFAULT_PORT}
            self._abort_if_unique_id_configured(updates=data, reload_on_update=False)
            # Found by searching: keep following the module if its address changes.
            return self.async_create_entry(title=TITLE, data=data, options={CONF_SCAN: True})
        if not new:
            return await self.async_step_none_found()
        return self.async_show_form(
            step_id="pick",
            data_schema=vol.Schema({vol.Required(CONF_HOST, default=next(iter(new))): vol.In(
                {h: f"{h} (device {k})" for h, k in new.items()})}),
        )

    async def async_step_none_found(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="none_found", menu_options=["discover", "manual"],
            description_placeholders={"configured": str(len(self._found))},
        )

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and (state := await _probe(user_input, errors)):
            await self.async_set_unique_id(state.device_key)
            # Re-adding a known pump just updates its address (reload via the
            # entry's update listener).
            self._abort_if_unique_id_configured(updates=user_input, reload_on_update=False)
            return self.async_create_entry(title=TITLE, data=user_input)
        return self.async_show_form(
            step_id="manual",
            data_schema=self.add_suggested_values_to_schema(SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_migrate(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Take over an install from when this integration was called adlar_castra."""
        candidates = legacy_entries(self.hass)
        if not candidates:
            return self.async_abort(reason="nothing_to_migrate")
        old = candidates[0]
        if user_input is None:
            return self.async_show_form(step_id="migrate", description_placeholders={"title": old.title})
        await self.async_set_unique_id(old.unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=old.title,
            data={**old.data, CONF_MIGRATE_FROM: old.entry_id},
            options=dict(old.options),
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the module's address (e.g. after a DHCP change)."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None and (state := await _probe(user_input, errors)):
            await self.async_set_unique_id(state.device_key)
            self._abort_if_unique_id_mismatch(reason="wrong_device")
            # The entry's update listener reloads it for the new address.
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, **user_input})
            return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(SCHEMA, user_input or dict(entry.data)),
            errors=errors,
        )


class AdlarOptionsFlow(OptionsFlow):
    """Configure: how the module is found (connection) and the other settings."""

    def __init__(self) -> None:
        self._search_task: asyncio.Task[str | None] | None = None
        self._found_host: str | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="init", menu_options=["connection", "settings"])

    async def async_step_connection(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_MODE] == MODE_AUTO:
                return await self.async_step_search()
            host = (user_input.get(CONF_HOST) or "").strip()
            if not host:
                errors[CONF_HOST] = "host_required"
            else:
                address = {CONF_HOST: host, CONF_PORT: user_input.get(CONF_PORT, DEFAULT_PORT)}
                if state := await _probe(address, errors):
                    if state.device_key != entry.unique_id:
                        errors["base"] = "wrong_device"
                    else:
                        self.hass.config_entries.async_update_entry(entry, data={**entry.data, **address})
                        # Fixed address: no automatic search when it stops answering.
                        return self.async_create_entry(data={**entry.options, CONF_SCAN: False})
        scan_on = entry.options.get(CONF_SCAN, DEFAULT_SCAN)
        defaults = user_input or {CONF_MODE: MODE_AUTO if scan_on else MODE_MANUAL,
                                  CONF_HOST: entry.data.get(CONF_HOST, ""),
                                  CONF_PORT: entry.data.get(CONF_PORT, DEFAULT_PORT)}
        schema = vol.Schema({
            vol.Required(CONF_MODE): SelectSelector(SelectSelectorConfig(
                options=[MODE_AUTO, MODE_MANUAL], translation_key=CONF_MODE, mode=SelectSelectorMode.LIST)),
            vol.Optional(CONF_HOST): str,
            vol.Optional(CONF_PORT): vol.All(int, vol.Range(min=1, max=65535)),
        })
        return self.async_show_form(
            step_id="connection",
            data_schema=self.add_suggested_values_to_schema(schema, defaults),
            errors=errors,
            description_placeholders={"host": str(entry.data.get(CONF_HOST, "?"))},
        )

    async def async_step_search(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Look for this heat pump's device key on the networks (progress screen)."""
        entry = self.config_entry
        if self._search_task is None:
            async def _find() -> str | None:
                hosts = await _search_hosts(self.hass, entry.data.get(CONF_HOST))
                return await find_module(entry.unique_id or "", hosts, entry.data.get(CONF_PORT, DEFAULT_PORT))
            self._search_task = self.hass.async_create_task(_find())
        if not self._search_task.done():
            return self.async_show_progress(step_id="search", progress_action="search",
                                            progress_task=self._search_task)
        try:
            self._found_host = self._search_task.result()
        except Exception:
            _LOGGER.warning("Network search for the heat pump failed", exc_info=True)
            self._found_host = None
        self._search_task = None
        return self.async_show_progress_done(next_step_id="search_result")

    async def async_step_search_result(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        if self._found_host is None:
            return self.async_abort(reason="not_found")
        if self._found_host != entry.data.get(CONF_HOST):
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: self._found_host})
        # Automatic: keep following the module if its address changes later.
        return self.async_create_entry(data={**entry.options, CONF_SCAN: True})

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(data={**options, **user_input})
        schema = vol.Schema(
            {
                vol.Required(CONF_NOTIFY, default=options.get(CONF_NOTIFY, DEFAULT_NOTIFY)): bool,
                vol.Required(CONF_RAW_LOG, default=options.get(CONF_RAW_LOG, DEFAULT_RAW_LOG)): bool,
                vol.Required(
                    CONF_RETENTION_DAYS,
                    default=options.get(CONF_RETENTION_DAYS, DEFAULT_RETENTION_DAYS),
                ): vol.All(int, vol.Range(min=1, max=3650)),
            }
        )
        return self.async_show_form(step_id="settings", data_schema=schema)
