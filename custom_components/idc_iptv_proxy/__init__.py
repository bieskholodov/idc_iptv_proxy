from __future__ import annotations

from datetime import timedelta
import json
import logging
import os
import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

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

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR]


def _resolve_ha_path(hass: HomeAssistant, raw_path: str) -> str:
    """Преобразует относительный путь в полный путь внутри директории /config."""
    if os.path.isabs(raw_path):
        return raw_path
    return hass.config.path(raw_path)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Настройка интеграции IDC IPTV Proxy."""
    cfg = {**entry.data, **entry.options}

    host = cfg.get(CONF_HOST, DEFAULT_HOST)
    login = cfg.get(CONF_LOGIN)
    password = cfg.get(CONF_PASSWORD)
    interval = cfg.get(CONF_INTERVAL, DEFAULT_INTERVAL)
    template_path = _resolve_ha_path(
        hass, cfg.get(CONF_TEMPLATE_PATH, DEFAULT_TEMPLATE_PATH)
    )
    output_path = _resolve_ha_path(
        hass, cfg.get(CONF_OUTPUT_PATH, DEFAULT_OUTPUT_PATH)
    )

    if not login or not password:
        raise ConfigEntryError("В конфигурации не заданы логин и пароль IDC")

    interval = max(30, int(interval))

    session = aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True),
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36"
            ),
            "Referer": "https://idc.md",
            "Origin": "https://idc.md",
        },
    )

    state: dict[str, str | None] = {
        "ss": None,
        "domain": "iptv-live.idc.md",
    }

    async def _login_and_get_token() -> tuple[str | None, str]:
        login_url = f"https://{host}/api/json/login"
        params = {
            "login": login,
            "pass": password,
            "settings": "all",
        }
        timeout = aiohttp.ClientTimeout(total=15)

        async with session.get(url=login_url, params=params, timeout=timeout) as resp:
            resp.raise_for_status()
            login_text = await resp.text()

        login_data: dict = {}
        try:
            parsed = json.loads(login_text)
            if isinstance(parsed, dict):
                login_data = parsed
        except json.JSONDecodeError:
            pass

        ssid = (
            login_data.get("sid")
            or login_data.get("SSID")
            or login_data.get("token")
        )
        if not ssid:
            match = re.search(
                r'"(?:sid|SSID|token)"\s*:\s*"([a-f0-9]{32})"',
                login_text,
                re.IGNORECASE,
            )
            if match:
                ssid = match.group(1)

        if not ssid:
            raise UpdateFailed("API IDC не вернул токен сессии (sid)")

        domain = state["domain"] or "iptv-live.idc.md"
        domains = re.findall(r"(iptv-[a-z0-9-]+\.idc\.md)", login_text, re.IGNORECASE)
        stream_domains = [d for d in domains if not d.lower().startswith("iptvn.")]
        if stream_domains:
            # IDC may return multiple hostnames; downstream requests need one hostname.
            domain = stream_domains[0]

        async with session.get(
            f"https://{host}/api/json/get_url",
            params={"SSID": ssid, "cid": "2"},
            timeout=timeout,
        ) as resp:
            resp.raise_for_status()
            url_text = await resp.text()

        m_ticket = re.search(r"ticket=([^&\"':+\s]+)", url_text)
        if not m_ticket:
            raise UpdateFailed(f"В ответе get_url не найден ticket: {url_text[:200]}")

        raw_ticket = unquote(m_ticket.group(1))
        encoded_ticket = quote(raw_ticket, safe="")

        index_url = f"https://{domain}/hls/2/index.m3u8?ticket={encoded_ticket}"
        async with session.get(index_url, timeout=timeout) as m3u8_resp:
            m3u8_resp.raise_for_status()
            final_url = str(m3u8_resp.url)
            m3u8_body = await m3u8_resp.text()

        m_ss = re.search(
            r"[?&]ss=([a-f0-9]{32})",
            f"{final_url}\n{m3u8_body}",
            re.IGNORECASE,
        )
        if not m_ss:
            raise UpdateFailed("Не удалось получить ss= из index.m3u8 по ticket")

        return m_ss.group(1), domain

    async def _check_stream_alive(domain: str, ss_token: str) -> bool | None:
        test_url = f"https://{domain}/hls/2/live1.m3u8?ss={ss_token}"
        timeout = aiohttp.ClientTimeout(total=8)
        try:
            async with session.get(test_url, timeout=timeout) as resp:
                if resp.status == 200:
                    body = await resp.text()
                    return "#EXTM3U" in body
                if resp.status in (401, 403, 404):
                    return False
        except (TimeoutError, aiohttp.ClientError):
            return None
        return False

    async def _async_update_data():
        try:
            current_ss = state["ss"]
            current_domain = state["domain"]

            if current_ss and current_domain:
                alive = await _check_stream_alive(current_domain, current_ss)
                if alive is True:
                    return state
                if alive is None:
                    raise UpdateFailed("Временный сбой сети при проверке потока IDC")

            new_ss, new_domain = await _login_and_get_token()
            if not new_ss:
                raise UpdateFailed("API IDC не вернул токен потока (ss)")

            if await _check_stream_alive(new_domain, new_ss) is not True:
                raise UpdateFailed(
                    "Новый токен не прошёл проверку live1.m3u8 — возможно, лимит сессий или смена домена"
                )

            state["ss"] = new_ss
            state["domain"] = new_domain

            await hass.async_add_executor_job(
                _update_playlist_file,
                template_path,
                output_path,
                new_domain,
                new_ss,
            )
            _LOGGER.info(
                "Получен живой токен IDC IPTV (ss=%s***), домен %s. Плейлист обновлен.",
                new_ss[:6],
                new_domain,
            )
            return state

        except aiohttp.ClientResponseError as err:
            if err.status in (401, 403):
                state["ss"] = None
            raise UpdateFailed(
                f"Ошибка HTTP {err.status} при работе с IDC: {err}"
            ) from err
        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(f"Ошибка поддержания сессии IDC IPTV: {err}") from err

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_method=_async_update_data,
        update_interval=timedelta(seconds=interval),
    )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "session": session,
    }

    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await session.close()
        hass.data[DOMAIN].pop(entry.entry_id, None)
        raise

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Перезагрузка интеграции при изменении настроек."""
    await hass.config_entries.async_reload(entry.entry_id)


def _update_playlist_file(
    template_path: str, output_path: str, new_domain: str, new_token: str
) -> None:
    """Обновление домена и токена ss в M3U-плейлисте."""
    if not os.path.exists(template_path):
        _LOGGER.warning(
            "Шаблон %s не найден, создаю базовый плейлист по умолчанию.", template_path
        )
        default_template = (
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-id="1" tvg-logo="https://idc.md" group-title="Общий",Россия 1\n'
            f"https://{new_domain}/hls/1/live1.m3u8?ss={new_token}\n"
            '#EXTINF:-1 tvg-id="2" tvg-logo="https://idc.md" group-title="Общий",ТСВ\n'
            f"https://{new_domain}/hls/2/live1.m3u8?ss={new_token}\n"
        )
        template_dir = os.path.dirname(template_path)
        if template_dir:
            os.makedirs(template_dir, exist_ok=True)
        with open(template_path, "w", encoding="utf-8") as f:
            f.write(default_template)

    with open(template_path, "r", encoding="utf-8") as file:
        lines = file.readlines()

    updated_lines = []
    for line in lines:
        stripped = line.strip()
        # Only rewrite IDC HLS stream URLs. Leave logos, EPG URLs, and other
        # HTTP resources untouched.
        if stripped.startswith(("http://", "https://")):
            parsed = urlsplit(stripped)
            if parsed.hostname and parsed.hostname.lower().endswith(".idc.md") and re.fullmatch(r"/hls/[^/]+/(?:live1\.m3u8|index\.m3u8)", parsed.path):
                query = [
                    (key, value)
                    for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                    if key.lower() != "ss"
                ]
                query.append(("ss", new_token))
                updated = urlunsplit((parsed.scheme, new_domain, parsed.path, urlencode(query), parsed.fragment))
                line_ending = line[len(stripped) :]
                line = f"{updated}{line_ending}"
        updated_lines.append(line)

    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    tmp_path = f"{output_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as tmp_file:
        tmp_file.writelines(updated_lines)
    os.replace(tmp_path, output_path)


