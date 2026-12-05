"""Talks to the spoolpick server on the local network."""
from __future__ import annotations

from typing import Any

import aiohttp

from homeassistant.exceptions import HomeAssistantError


class SpoolpickApi:
    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        self._session = session
        self.url = url.rstrip("/")

    async def get(self, path: str, **params: Any) -> Any:
        try:
            async with self._session.get(f"{self.url}{path}", params=params,
                                         timeout=aiohttp.ClientTimeout(total=20)) as resp:
                resp.raise_for_status()
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Spoolpick unreachable: {err}") from err

    async def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            async with self._session.post(f"{self.url}{path}", json=payload,
                                          timeout=aiohttp.ClientTimeout(total=30)) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"Spoolpick unreachable: {err}") from err
        if isinstance(data, dict) and data.get("ok") is False:
            raise HomeAssistantError(data.get("error") or "Spoolpick refused that")
        return data
