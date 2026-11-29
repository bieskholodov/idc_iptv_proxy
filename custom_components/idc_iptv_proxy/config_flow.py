from __future__ import annotations

import json
import re
from typing import Any

import aiohttp
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol

from .const import (
    CONF_HOST,
    CONF_INTERVAL,
    CONF_LOGIN,
    CONF_OUTPUT_PATH,
    CONF_PASSWORD,
    CONF_TEMPLATE_PATH,
    DEFAULT_HOST,
    DEFAULT_INTERVAL,
    DEFAULT_OUTPUT_PATH,
    DEFAULT_TEMPLATE_PATH,
    DOMAIN,
)


async def _validate_idc_credentials(
    hass, host: str, login: str, password: str
) -> str | None:
    """Проверка авторизации на сервере IDC. Возвращает ключ ошибки или None при успехе."""
    session = async_get_clientsession(hass)
    url = f"https://{host}/api/json/login"
    params = {
        "login": login,
        "pass": password,
        "settings": "all",
    }
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with session.get(url, params=params, timeout=timeout) as resp:
            if resp.status != 200:
                return "cannot_connect"
            text = await resp.text()
    except Exception:
        return "cannot_connect"

    ssid = None
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            ssid = data.get("sid") or data.get("SSID") or data.get("token")
    except json.JSONDecodeError:
        pass

    if not ssid:
        match = re.search(
            r'"(?:sid|SSID|token)"\s*:\s*"([a-f0-9]{32})"',
            text,
            re.IGNORECASE,
        )
        if match:
            ssid = match.group(1)

    if not ssid:
        return "invalid_auth"

    return None


class IdcIptvConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Поток первоначальной настройки интеграции IDC IPTV Proxy."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> IdcIptvOptionsFlow:
        return IdcIptvOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            error = await _validate_idc_credentials(
                self.hass,
                user_input[CONF_HOST],
                user_input[CONF_LOGIN],
                user_input[CONF_PASSWORD],
            )
            if error is None:
                return self.async_create_entry(
                    title=f"IDC IPTV ({user_input[CONF_LOGIN]})",
                    data=user_input,
                )
            errors["base"] = error

        schema = vol.Schema(
            {
                vol.Required(CONF_LOGIN): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(CONF_HOST, default=DEFAULT_HOST): str,
                vol.Optional(CONF_INTERVAL, default=DEFAULT_INTERVAL): vol.All(
                    vol.Coerce(int), vol.Range(min=30, max=3600)
                ),
                vol.Optional(CONF_TEMPLATE_PATH, default=DEFAULT_TEMPLATE_PATH): str,
                vol.Optional(CONF_OUTPUT_PATH, default=DEFAULT_OUTPUT_PATH): str,
            }
        )

        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )


class IdcIptvOptionsFlow(config_entries.OptionsFlow):
    """Поток изменения настроек после установки интеграции."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}
        current = {**self._config_entry.data, **self._config_entry.options}

        if user_input is not None:
            error = await _validate_idc_credentials(
                self.hass,
                user_input[CONF_HOST],
                user_input[CONF_LOGIN],
                user_input[CONF_PASSWORD],
            )
            if error is None:
                return self.async_create_entry(title="", data=user_input)
            errors["base"] = error

        schema = vol.Schema(
            {
                vol.Required(CONF_LOGIN, default=current.get(CONF_LOGIN, "")): str,
                vol.Required(
                    CONF_PASSWORD, default=current.get(CONF_PASSWORD, "")
                ): str,
                vol.Optional(
                    CONF_HOST, default=current.get(CONF_HOST, DEFAULT_HOST)
                ): str,
                vol.Optional(
                    CONF_INTERVAL,
                    default=current.get(CONF_INTERVAL, DEFAULT_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=30, max=3600)),
                vol.Optional(
                    CONF_TEMPLATE_PATH,
                    default=current.get(CONF_TEMPLATE_PATH, DEFAULT_TEMPLATE_PATH),
                ): str,
                vol.Optional(
                    CONF_OUTPUT_PATH,
                    default=current.get(CONF_OUTPUT_PATH, DEFAULT_OUTPUT_PATH),
                ): str,
            }
        )

        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )
