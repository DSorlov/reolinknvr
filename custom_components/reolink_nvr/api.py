"""Direct Reolink NVR API client.

Lightweight async client that talks directly to the Reolink HTTP JSON API.
Replaces reolink-aio which doesn't work with newer NVR firmware (GetAbility
not supported, HTTPS self-signed cert issues).
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
from time import monotonic
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Timeout for individual API calls (seconds)
API_TIMEOUT = 8


class ReolinkNvrApiError(Exception):
    """General API error."""


class ReolinkAuthError(ReolinkNvrApiError):
    """Authentication error."""


class ReolinkConnectionError(ReolinkNvrApiError):
    """Connection error."""


class ReolinkNvrApi:
    """Async client for a Reolink NVR's HTTP JSON API."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        port: int = 443,
        use_https: bool = True,
    ) -> None:
        """Initialize the API client."""
        self._host = host
        self._username = username
        self._password = password
        self._port = port
        self._use_https = use_https
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._token_generation = 0
        self._login_lock = asyncio.Lock()
        self._snapshot_semaphore = asyncio.Semaphore(4)
        self._snapshot_warning_at = float("-inf")
        self._session: aiohttp.ClientSession | None = None

        # NVR info (populated after login)
        self.nvr_name: str = ""
        self.model: str = ""
        self.serial: str = ""
        self.mac_address: str = ""
        self.sw_version: str = ""
        self.hardware_version: str = ""
        self.num_channels: int = 0

        # Per-channel info (populated after get_host_data)
        self.channels: dict[int, ChannelInfo] = {}

        # Network info
        self.rtsp_port: int = 554

    def to_cache_dict(self) -> dict[str, Any]:
        """Serialize NVR + channel data for persistent cache."""
        return {
            "nvr_name": self.nvr_name,
            "model": self.model,
            "serial": self.serial,
            "mac_address": self.mac_address,
            "sw_version": self.sw_version,
            "hardware_version": self.hardware_version,
            "num_channels": self.num_channels,
            "rtsp_port": self.rtsp_port,
            "channels": {str(ch): info.to_dict() for ch, info in self.channels.items()},
        }

    def load_from_cache(self, data: dict[str, Any]) -> None:
        """Populate NVR + channel data from a cached dict."""
        self.nvr_name = data.get("nvr_name", "")
        self.model = data.get("model", "")
        self.serial = data.get("serial", "")
        self.mac_address = data.get("mac_address", "")
        self.sw_version = data.get("sw_version", "")
        self.hardware_version = data.get("hardware_version", "")
        self.num_channels = data.get("num_channels", 0)
        self.rtsp_port = data.get("rtsp_port", 554)
        self.channels = {
            int(ch): ChannelInfo.from_dict(ch_data)
            for ch, ch_data in data.get("channels", {}).items()
        }

    @property
    def _base_url(self) -> str:
        scheme = "https" if self._use_https else "http"
        return f"{scheme}://{self._host}:{self._port}"

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """Get or create an aiohttp session with SSL disabled for self-signed certs."""
        if self._session is None or self._session.closed:
            # Use SSLContext directly to avoid blocking calls from
            # ssl.create_default_context() (load_default_certs, set_default_verify_paths)
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
            connector = aiohttp.TCPConnector(ssl=ssl_ctx)
            timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)
            self._session = aiohttp.ClientSession(connector=connector, timeout=timeout)
        return self._session

    async def _api_call(
        self, cmd: str, param: dict[str, Any] | None = None, action: int = 0
    ) -> list[dict[str, Any]]:
        """Make a single API call to the NVR."""
        try:
            authenticated = cmd not in ("Login", "Logout")
            if authenticated:
                await self.login()
            session = await self._ensure_session()
            body = [{"cmd": cmd, "action": action, "param": param or {}}]
            for attempt in range(2):
                generation = self._token_generation
                params = {"cmd": cmd}
                if self._token and cmd != "Login":
                    params["token"] = self._token
                async with session.post(
                    f"{self._base_url}/cgi-bin/api.cgi", params=params, json=body
                ) as resp:
                    text = await resp.text()
                    auth_error = resp.status in (401, 403)
                    result = [] if auth_error else json.loads(text)
                    if not auth_error:
                        if (
                            not isinstance(result, list)
                            or not result
                            or not all(isinstance(item, dict) for item in result)
                        ):
                            raise ReolinkNvrApiError(f"Invalid response for {cmd}")
                        auth_error = self._is_auth_error(result)
                    if not auth_error:
                        resp.raise_for_status()
                if auth_error:
                    if authenticated and attempt == 0:
                        await self.login(_generation=generation)
                        continue
                    raise ReolinkAuthError(
                        f"Authentication failed for {cmd} on {self._host}"
                    )
                for item in result:
                    if item.get("code") != 0:
                        error_type = (
                            ReolinkAuthError if cmd == "Login" else ReolinkNvrApiError
                        )
                        raise error_type(
                            f"{cmd} failed on {self._host}: {item.get('error', {})}"
                        )
                return result
        except ReolinkNvrApiError:
            raise
        except aiohttp.ClientError as err:
            raise ReolinkConnectionError(
                f"Connection error to {self._host}: {err}"
            ) from err
        except Exception as err:
            raise ReolinkNvrApiError(
                f"API error for {cmd} on {self._host}: {err}"
            ) from err

    @staticmethod
    def _is_auth_error(result: Any) -> bool:
        """Recognize expired or invalid sessions in JSON responses."""
        if isinstance(result, dict):
            result = [result]
        if not isinstance(result, list):
            return False
        for item in result:
            if not isinstance(item, dict):
                continue
            error = item.get("error", {})
            if not isinstance(error, dict):
                continue
            detail = str(error.get("detail", "")).lower()
            if (
                error.get("rspCode") in (-6, "-6")
                or "please login first" in detail
                or "token" in detail
            ):
                return True
        return False

    async def login(self, *, _generation: int | None = None) -> None:
        """Obtain a fresh token once, sharing renewal across concurrent callers."""
        async with self._login_lock:
            if (
                self._token
                and monotonic() < self._token_expires_at
                and (_generation is None or _generation != self._token_generation)
            ):
                return
            self._token_expires_at = 0.0
            result = await self._api_call(
                "Login",
                {"User": {"userName": self._username, "password": self._password}},
            )
            try:
                token = result[0]["value"]["Token"]
                lease = float(token.get("leaseTime", 3600))
                name = token["name"]
                if not isinstance(name, str) or not name or not lease > 0:
                    raise ValueError("Invalid token or lease")
            except (KeyError, TypeError, ValueError) as err:
                raise ReolinkAuthError(
                    f"Invalid Login response from {self._host}"
                ) from err
            self._token = name
            self._token_expires_at = monotonic() + lease - min(60, lease * 0.1)
            self._token_generation += 1
            _LOGGER.debug("Authenticated with Reolink NVR %s", self._host)

    async def logout(self) -> None:
        """Log out and close the session."""
        if self._token:
            try:
                await self._api_call("Logout")
            except Exception:
                _LOGGER.debug("Error during logout", exc_info=True)
            self._token = None
            self._token_expires_at = 0.0

        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def get_host_data(self) -> None:
        """Login and fetch NVR info + channel status + network config."""
        await self.login()

        # Device info
        result = await self._api_call("GetDevInfo")
        dev = result[0]["value"]["DevInfo"]
        self.nvr_name = dev.get("name", "NVR")
        self.model = dev.get("model", "Unknown")
        self.serial = dev.get("serial", dev.get("detail", ""))
        self.sw_version = dev.get("firmVer", "")
        self.hardware_version = dev.get("hardVer", "")
        self.num_channels = dev.get("channelNum", 0)

        # Network info (MAC + RTSP port)
        try:
            result = await self._api_call("GetLocalLink")
            link = result[0]["value"]["LocalLink"]
            self.mac_address = link.get("mac", "")
        except Exception:
            _LOGGER.debug("Could not get MAC address", exc_info=True)

        try:
            result = await self._api_call("GetNetPort")
            ports = result[0]["value"]["NetPort"]
            self.rtsp_port = ports.get("rtspPort", 554)
        except Exception:
            _LOGGER.debug("Could not get network ports", exc_info=True)

        # Channel status
        await self._refresh_channels()

    async def _refresh_channels(self) -> None:
        """Fetch channel status and discover capabilities for online channels."""
        result = await self._api_call("GetChannelstatus")
        statuses = result[0]["value"]["status"]

        for ch_status in statuses:
            ch = ch_status["channel"]
            online = ch_status.get("online", 0) == 1
            name = ch_status.get("name", f"Channel {ch}")

            if ch not in self.channels:
                self.channels[ch] = ChannelInfo(channel=ch, name=name, online=online)
            else:
                self.channels[ch].name = name
                self.channels[ch].online = online

        # Fetch per-channel abilities in one call (PTZ detection, etc.)
        await self._fetch_channel_abilities()

        # Discover capabilities for online channels (essential data only)
        online_channels = [ch for ch, info in self.channels.items() if info.online]
        for ch in online_channels:
            await self._discover_channel_essentials(ch)

    async def _fetch_channel_abilities(self) -> None:
        """Fetch GetAbility once to detect per-channel PTZ and doorbell support."""
        try:
            result = await self._api_call(
                "GetAbility", {"User": {"userName": self._username}}
            )
            ability = result[0].get("value", {}).get("Ability", {})
            chn_list = ability.get("abilityChn", [])
            for idx, ch_ab in enumerate(chn_list):
                if idx not in self.channels:
                    continue
                ptz_type = ch_ab.get("ptzType", {})
                if ptz_type.get("ver", 0) > 0:
                    self.channels[idx].ptz_supported = True
                else:
                    self.channels[idx].ptz_supported = False
                    self.channels[idx].ptz_presets = {}
                # Doorbell detection
                doorbell_light = ch_ab.get("supportDoorbellLight", {})
                self.channels[idx].is_doorbell = doorbell_light.get("ver", 0) > 0
        except Exception:
            _LOGGER.debug("Could not fetch channel abilities", exc_info=True)

    async def _discover_channel_essentials(self, channel: int) -> None:
        """Discover essential capabilities: AI detection + RTSP URLs.

        Runs during initial setup. Keeps it fast by only fetching what's
        needed for entity creation.
        """
        ch_info = self.channels[channel]

        # AI detection capabilities
        try:
            result = await self._api_call("GetAiState", {"channel": channel})
            ai_val = result[0].get("value", {})
            ch_info.ai_people = (
                isinstance(ai_val.get("people"), dict)
                and ai_val["people"].get("support", 0) == 1
            )
            ch_info.ai_vehicle = (
                isinstance(ai_val.get("vehicle"), dict)
                and ai_val["vehicle"].get("support", 0) == 1
            )
            ch_info.ai_pet = (
                isinstance(ai_val.get("dog_cat"), dict)
                and ai_val["dog_cat"].get("support", 0) == 1
            )
        except Exception:
            _LOGGER.debug("Could not get AI state for ch %d", channel)

        # RTSP URLs
        try:
            result = await self._api_call("GetRtspUrl", {"channel": channel})
            urls = result[0]["value"]["rtspUrl"]
            ch_info.rtsp_main = urls.get("mainStream", "")
            ch_info.rtsp_sub = urls.get("subStream", "")
        except Exception:
            _LOGGER.debug("Could not get RTSP URLs for ch %d", channel)

    async def discover_channel_extras(self, channel: int) -> None:
        """Discover optional capabilities: audio, IR, PTZ.

        Called lazily after initial setup to avoid overwhelming the NVR.
        """
        ch_info = self.channels.get(channel)
        if ch_info is None or ch_info._extras_discovered:
            return

        # Audio
        try:
            result = await self._api_call("GetAudioCfg", {"channel": channel})
            ch_info.has_speaker = result[0].get("code") == 0
            if ch_info.has_speaker:
                ch_info.volume = result[0]["value"]["AudioCfg"].get("volume", 100)
        except Exception:
            _LOGGER.debug("Could not get audio config for ch %d", channel)

        # IR lights
        try:
            result = await self._api_call("GetIrLights", {"channel": channel})
            if result[0].get("code") == 0:
                ch_info.has_ir = True
                ch_info.ir_state = result[0]["value"]["IrLights"].get("state", "Auto")
        except Exception:
            _LOGGER.debug("Could not get IR state for ch %d", channel)

        # PTZ presets — only load for channels already detected as PTZ by GetAbility
        if ch_info.ptz_supported:
            try:
                result = await self._api_call("GetPtzPreset", {"channel": channel})
                presets = result[0].get("value", {}).get("PtzPreset", [])
                ch_info.ptz_presets = {
                    p["id"]: p["name"]
                    for p in presets
                    if p.get("enable", 0) == 1 and p.get("name")
                }
            except Exception:
                _LOGGER.debug("Could not load PTZ presets for ch %d", channel)

        ch_info._extras_discovered = True

    # --- State polling ---

    async def get_states(self) -> dict[int, dict[str, Any]]:
        """Poll current detection states for all online channels."""
        states: dict[int, dict[str, Any]] = {}

        # Refresh channel online status
        try:
            result = await self._api_call("GetChannelstatus")
            for ch_status in result[0]["value"]["status"]:
                ch = ch_status["channel"]
                if ch in self.channels:
                    self.channels[ch].online = ch_status.get("online", 0) == 1
                    self.channels[ch].name = ch_status.get(
                        "name", self.channels[ch].name
                    )
        except ReolinkAuthError:
            raise
        except Exception:
            _LOGGER.debug("Error refreshing channel status", exc_info=True)

        for ch, ch_info in self.channels.items():
            if not ch_info.online:
                continue

            state: dict[str, Any] = {
                "online": True,
                "name": ch_info.name,
                "motion": False,
                "person": False,
                "vehicle": False,
                "pet": False,
                "doorbell": False,
                "ptz_supported": ch_info.ptz_supported,
                "has_speaker": ch_info.has_speaker,
            }

            # Motion detection
            try:
                result = await self._api_call("GetMdState", {"channel": ch})
                state["motion"] = result[0]["value"].get("state", 0) == 1
            except ReolinkAuthError:
                raise
            except Exception:
                pass

            # AI detection
            try:
                result = await self._api_call("GetAiState", {"channel": ch})
                ai = result[0].get("value", {})
                if ch_info.ai_people and isinstance(ai.get("people"), dict):
                    state["person"] = ai["people"].get("alarm_state", 0) == 1
                if ch_info.ai_vehicle and isinstance(ai.get("vehicle"), dict):
                    state["vehicle"] = ai["vehicle"].get("alarm_state", 0) == 1
                if ch_info.ai_pet and isinstance(ai.get("dog_cat"), dict):
                    state["pet"] = ai["dog_cat"].get("alarm_state", 0) == 1
                # Doorbell ring — exposed as 'visitor' on supported cameras
                if ch_info.is_doorbell and isinstance(ai.get("visitor"), dict):
                    state["doorbell"] = ai["visitor"].get("alarm_state", 0) == 1
            except ReolinkAuthError:
                raise
            except Exception:
                pass

            states[ch] = state

        return states

    # --- Commands ---

    async def set_ptz_command(
        self, channel: int, command: str, speed: int = 25, preset: int | None = None
    ) -> None:
        """Send a PTZ command."""
        param: dict[str, Any] = {
            "channel": channel,
            "op": command,
            "speed": speed,
        }
        if preset is not None:
            param["id"] = preset

        await self._api_call("PtzCtrl", param)

    async def set_volume(self, channel: int, volume: int) -> None:
        """Set speaker volume for a channel."""
        await self._api_call(
            "SetAudioCfg",
            {"AudioCfg": {"channel": channel, "volume": volume}},
        )

    async def set_ir_lights(self, channel: int, state: str) -> None:
        """Set IR lights state ('Auto' or 'Off')."""
        await self._api_call(
            "SetIrLights",
            {"IrLights": {"channel": channel, "state": state}},
        )

    async def get_snapshot(self, channel: int) -> bytes | None:
        """Get a JPEG snapshot from a channel."""
        try:
            async with self._snapshot_semaphore:
                await self.login()
                session = await self._ensure_session()
                for attempt in range(2):
                    generation = self._token_generation
                    params = {
                        "cmd": "Snap",
                        "channel": channel,
                        "rs": "flushbuf",
                        "token": self._token,
                    }
                    async with session.get(
                        f"{self._base_url}/cgi-bin/api.cgi", params=params
                    ) as resp:
                        body = await resp.read()
                        content_type = resp.headers.get("Content-Type", "").lower()
                        if (
                            resp.status == 200
                            and body
                            and (
                                content_type.startswith("image/")
                                or body.startswith(b"\xff\xd8")
                            )
                        ):
                            return body
                        try:
                            auth_error = self._is_auth_error(json.loads(body))
                        except (ValueError, UnicodeDecodeError):
                            detail = body.decode("utf-8", errors="replace").lower()
                            auth_error = (
                                "please login first" in detail or "token" in detail
                            )
                        auth_error = auth_error or resp.status in (401, 403)
                    if auth_error and attempt == 0:
                        await self.login(_generation=generation)
                        continue
                    raise ReolinkNvrApiError(
                        "Snapshot response was not a successful image"
                    )
        except (ReolinkNvrApiError, aiohttp.ClientError, TimeoutError) as err:
            now = monotonic()
            if now - self._snapshot_warning_at >= 60:
                self._snapshot_warning_at = now
                _LOGGER.warning(
                    "Error getting snapshot for ch %d on %s: %s",
                    channel,
                    self._host,
                    err,
                )
        return None


class ChannelInfo:
    """Holds discovered info and capabilities for a single NVR channel."""

    def __init__(self, channel: int, name: str, online: bool) -> None:
        """Initialize channel info."""
        self.channel = channel
        self.name = name
        self.online = online

        # RTSP URLs (from GetRtspUrl)
        self.rtsp_main: str = ""
        self.rtsp_sub: str = ""

        # AI detection support
        self.ai_people: bool = False
        self.ai_vehicle: bool = False
        self.ai_pet: bool = False

        # Audio
        self.has_speaker: bool = False
        self.volume: int = 100

        # PTZ
        self.ptz_supported: bool = False
        self.ptz_presets: dict[int, str] = {}

        # Doorbell
        self.is_doorbell: bool = False

        # IR lights
        self.has_ir: bool = False
        self.ir_state: str = "Auto"

        # Whether extras (audio, IR, PTZ) have been discovered
        self._extras_discovered: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a dict for cache storage."""
        return {
            "channel": self.channel,
            "name": self.name,
            "online": self.online,
            "rtsp_main": self.rtsp_main,
            "rtsp_sub": self.rtsp_sub,
            "ai_people": self.ai_people,
            "ai_vehicle": self.ai_vehicle,
            "ai_pet": self.ai_pet,
            "has_speaker": self.has_speaker,
            "volume": self.volume,
            "ptz_supported": self.ptz_supported,
            "ptz_presets": {str(k): v for k, v in self.ptz_presets.items()},
            "is_doorbell": self.is_doorbell,
            "has_ir": self.has_ir,
            "ir_state": self.ir_state,
            "extras_discovered": self._extras_discovered,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChannelInfo:
        """Deserialize from a cached dict."""
        info = cls(
            channel=data["channel"],
            name=data.get("name", f"Channel {data['channel']}"),
            online=data.get("online", False),
        )
        info.rtsp_main = data.get("rtsp_main", "")
        info.rtsp_sub = data.get("rtsp_sub", "")
        info.ai_people = data.get("ai_people", False)
        info.ai_vehicle = data.get("ai_vehicle", False)
        info.ai_pet = data.get("ai_pet", False)
        info.has_speaker = data.get("has_speaker", False)
        info.volume = data.get("volume", 100)
        info.ptz_supported = data.get("ptz_supported", False)
        info.ptz_presets = {int(k): v for k, v in data.get("ptz_presets", {}).items()}
        info.is_doorbell = data.get("is_doorbell", False)
        info.has_ir = data.get("has_ir", False)
        info.ir_state = data.get("ir_state", "Auto")
        info._extras_discovered = data.get("extras_discovered", False)
        return info
