"""
API client for interacting with the PetsSeries backend services.

This module provides the PetsSeriesClient class, which handles authentication,
data retrieval, and device management for the PetsSeries application.
"""

import asyncio
import hashlib
import json
import logging
from typing import Any, Callable, Dict, List, Optional, Union

import aiohttp  # type: ignore[import-not-found]

from .auth import AuthManager
from .backends import BACKENDS, PET_SERIES, Backend, backend_for
from .config import Config
from .constants import DeviceConstants, HTTPStatus, Timeouts, UserAgents
from .decorators import handle_api_errors, validate_device_id, validate_local_key
from .devices import DevicesManager
from .discovery import DiscoveryManager
from .events import EventsManager
from .exceptions import CommandNotSentError, PetsSeriesValidationError
from .homes import HomesManager

# Import MealsManager
from .meals import MealsManager
from .models import (
    Consumer,
    Device,
    Home,
    ModeDevice,
    User,
    VoiceRecording,
)
from .session import create_ssl_context
from .tuya_cloud import get_tuya_credentials_from_philips, tuya_mobile_action_from_philips
from .tuya_mobile import TuyaMobileClient
from .tuya_app import TuyaSession, build_signer

# Optional import for Tuya local control
try:
    from .tuya import TuyaClient, TuyaError
except ImportError:
    TuyaClient = None  # type: ignore[assignment, misc]
    TuyaError = Exception  # type: ignore[assignment, misc]

_LOGGER = logging.getLogger(__name__)


class PetsSeriesClient:
    # pylint: disable=too-many-public-methods
    """
    Client for interacting with the PetsSeries API.

    Provides methods to authenticate, retrieve user and device information,
    and manage device settings.
    """

    def __init__(
        self,
        token_file="tokens.json",
        access_token=None,
        refresh_token=None,
        tuya_credentials: Optional[Dict[str, str]] = None,
        token_save_callback: Optional[Callable] = None,
        id_token=None,
    ):
        self.auth = AuthManager(
            token_file, access_token, refresh_token, save_callback=token_save_callback
        )
        self.auth.id_token = id_token
        self.session: Optional[aiohttp.ClientSession] = None
        self.headers: Dict[str, str] = {}
        self.headers_token: Dict[str, str] = {}
        self.timeout = aiohttp.ClientTimeout(total=Timeouts.REQUEST)
        self.config = Config()
        self.tuya_client: Optional[TuyaClient] = None  # type: ignore
        self.tuya_device_credentials: list = []  # List of device credentials (manually set)
        # Cached Tuya mobile sessions, one per Philips app (backend key), reused
        # across cloud calls. Re-logging in on every call trips Tuya's daily
        # login cap (USER_SESSION_LIMIT), so each is logged in once and reused
        # until it expires.
        self._tuya_sessions: Dict[str, TuyaSession] = {}
        # Dial code of the account's country for the Tuya thirdLogin of an app
        # without a fixed code (HomeID). Set per client, so two clients for
        # accounts in different countries do not share the process-wide
        # PETSERIES_TUYA_COUNTRY_CODE.
        self.tuya_country_code: Optional[str] = None
        self._tuya_lock = asyncio.Lock()
        # Device id -> backend key, filled by get_devices(). A device the client
        # has not listed yet is taken to be a Pet Series app device.
        self._device_backends: Dict[str, str] = {}

        # Initialize managers
        self.meals = MealsManager(self)
        self.events = EventsManager(self)
        self.homes_manager = HomesManager(self)
        self.devices_manager = DevicesManager(self)
        self.discovery_manager = DiscoveryManager(self.session)

        if tuya_credentials:
            if TuyaClient is None:
                _LOGGER.error(
                    "TuyaClient not available. Install 'tinytuya' to enable Tuya support."
                )
                raise ImportError(
                    "TuyaClient not available. Install 'tinytuya' to enable Tuya support."
                )
            try:
                self.tuya_client = TuyaClient(
                    client_id=tuya_credentials["client_id"],
                    ip=tuya_credentials["ip"],
                    local_key=tuya_credentials["local_key"],
                    version=float(
                        tuya_credentials.get(
                            "version", DeviceConstants.DEFAULT_TUYA_VERSION
                        )
                    ),
                )
                _LOGGER.info("TuyaClient initialized successfully.")
            except TuyaError as e:
                _LOGGER.error("Failed to initialize TuyaClient: %s", e)
                raise

    async def get_client(self) -> aiohttp.ClientSession:
        # pylint: disable=duplicate-code
        """
        Get an aiohttp.ClientSession with certifi's CA bundle.

        Initializes the session if it doesn't exist.
        """
        if self.session is None:
            ssl_context = await create_ssl_context()
            connector = aiohttp.TCPConnector(ssl=ssl_context)
            self.session = aiohttp.ClientSession(
                timeout=self.timeout, connector=connector
            )
            _LOGGER.debug("aiohttp.ClientSession initialized with certifi CA bundle.")
        assert self.session is not None
        return self.session

    async def initialize(self) -> None:
        """
        Initialize the client by loading tokens and refreshing the access token if necessary.
        """
        if self.auth.access_token and self.auth.refresh_token:
            await self.auth.save_tokens(
                str(self.auth.access_token), str(self.auth.refresh_token)
            )
        await self.auth.load_tokens()
        if await self.auth.is_token_expired():
            _LOGGER.info("Access token expired, refreshing...")
            await self.auth.refresh_access_token()
        await self._refresh_headers()

    async def _refresh_headers(self) -> None:
        """
        Refresh the headers with the latest access token.
        """
        access_token = await self.auth.get_access_token()
        self.headers = {
            "Accept-Encoding": "gzip",
            "Authorization": f"Bearer {access_token}",
            "Connection": "keep-alive",
            "User-Agent": UserAgents.CLIENT,
        }
        self.headers_token = {
            "Accept-Encoding": "gzip",
            "Accept": "application/json",
            "Connection": "keep-alive",
            "Host": "cdc.accounts.home.id",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": UserAgents.TOKEN,
        }
        _LOGGER.debug("Headers refreshed successfully.")

    async def close(self) -> None:
        """
        Close the client session and save tokens.
        """
        if self.session:
            await self.session.close()
            self.session = None
            _LOGGER.debug("aiohttp.ClientSession closed.")
        for tuya in list(self._tuya_sessions.values()):
            await tuya.http.close()
        self._tuya_sessions.clear()
        await self.auth.close()

    def _find_device_credential(self, device_id: str) -> Optional[Dict[str, Any]]:
        """
        Find a device credential by device_id.

        Args:
            device_id: The Tuya device ID to search for.

        Returns:
            The device credential dictionary if found, None otherwise.
        """
        for device in self.tuya_device_credentials:
            if device.get("device_id") == device_id:
                return device
        return None

    def get_device_credentials(
        self, device_id: Optional[str] = None
    ) -> Union[List[Dict[str, Any]], Dict[str, Any], None]:
        """
        Get Tuya credentials for a specific device or all devices.

        Args:
            device_id: Optional device ID to filter by. If None, returns all devices.

        Returns:
            If device_id is provided: A single device credential dict or None if not found.
            If device_id is None: List of all device credentials.
        """
        if device_id is None:
            return self.tuya_device_credentials

        return self._find_device_credential(device_id)

    @validate_device_id
    def get_device_local_key(self, device_id: str) -> Optional[str]:
        """
        Get the local key for a specific device.

        Args:
            device_id: The Tuya device ID.

        Returns:
            The local key string or None if device not found.

        Raises:
            PetsSeriesValidationError: If device_id is invalid.
        """
        device = self._find_device_credential(device_id)
        return device.get("local_key") if device else None

    @validate_device_id
    def get_device_ip(self, device_id: str) -> Optional[str]:
        """
        Get the local IP address for a specific device.

        Args:
            device_id: The Tuya device ID.

        Returns:
            The IP address string or None if device not found or IP unavailable.

        Raises:
            PetsSeriesValidationError: If device_id is invalid.
        """
        device = self._find_device_credential(device_id)
        return device.get("ip") if device else None

    @validate_device_id
    @validate_local_key
    def set_device_credentials(
        self,
        device_id: str,
        local_key: str,
        ip: Optional[str] = None,
        name: Optional[str] = None,
    ) -> None:
        """
        Manually set device credentials (localKey, IP) for a device.

        You can obtain the localKey through other means (e.g., from Tuya IoT Platform,
        or the tinytuya wizard).

        Args:
            device_id: The Tuya device ID (same as vendor_id from Philips API).
                       Must be a non-empty string.
            local_key: The device's local encryption key. Must be a non-empty string.
            ip: Optional local IP address of the device (e.g., "192.168.1.100").
            name: Optional device name for easier identification.

        Raises:
            PetsSeriesValidationError: If device_id or local_key is invalid.

        Example:
            >>> client = PetsSeriesClient()
            >>> await client.initialize()
            >>> client.set_device_credentials(
            ...     device_id="",
            ...     local_key="",
            ...     ip="192.168.1.100",
            ...     name="Pet Feeder"
            ... )
        """
        # Check if device already exists
        device = self._find_device_credential(device_id)
        if device:
            device["local_key"] = local_key
            if ip:
                device["ip"] = ip
            if name:
                device["name"] = name
            _LOGGER.info("Updated credentials for device %s", device_id)
            return

        # Add new device
        new_device: Dict[str, Any] = {
            "device_id": device_id,
            "local_key": local_key,
        }
        if ip:
            new_device["ip"] = ip
        if name:
            new_device["name"] = name

        self.tuya_device_credentials.append(new_device)
        _LOGGER.info("Added credentials for device %s", device_id)

    async def ensure_token_valid(self) -> None:
        """
        Ensure the access token is valid, refreshing it if necessary.
        """
        if await self.auth.is_token_expired():
            _LOGGER.info("Access token expired, refreshing...")
            await self.auth.refresh_access_token()
            await self._refresh_headers()

    @handle_api_errors("get user info")
    async def get_user_info(self) -> User:
        """
        Get user information from the UserInfo endpoint.

        Returns:
            User: User information object.

        Raises:
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        await self.ensure_token_valid()
        session = await self.get_client()
        async with session.get(
            self.config.user_info_url, headers=self.headers
        ) as response:
            response.raise_for_status()
            data = await response.json()
            # Only `sub` is guaranteed by OIDC. CDC omits `name` when the
            # profile has no name at all, and omits `given_name` when only a
            # last name is set, so indexing either one turns a working account
            # into a KeyError that surfaces as a login failure.
            return User(
                sub=data["sub"],
                name=data.get("name"),
                given_name=data.get("given_name"),
                picture=data.get("picture"),
                locale=data.get("locale"),
                email=data.get("email"),
            )

    @handle_api_errors("get consumer")
    async def get_consumer(self) -> Consumer:
        """
        Get Consumer information from the Consumer endpoint.

        Returns:
            Consumer: Consumer information object.

        Raises:
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        await self.ensure_token_valid()
        session = await self.get_client()
        async with session.get(
            self.config.consumer_url, headers=self.headers
        ) as response:
            response.raise_for_status()
            data = await response.json()
            # New consumer endpoint returns additional fields
            consumer = Consumer(
                id=str(data.get("id", "")),
                country_code=str(data.get("countryCode", "")),
                url=str(data.get("url", "")),
            )
            consumer.language = data.get("language")
            consumer.identities = data.get("identities")
            consumer.identities_url = data.get("identitiesUrl")
            consumer.installations = data.get("installations")
            consumer.installations_url = data.get("installationsUrl")
            return consumer

    @handle_api_errors("get homes")
    async def get_homes(self) -> list[Home]:
        """
        Get the user's homes from every Philips app backend.

        A feeder set up in the Philips HomeID app lives on a different backend
        than one set up in the Pet Series app, so both are read. Each Home
        records its backend in ``Home.backend``. An error from either backend
        raises: a list missing one backend's homes would read as devices that
        were removed.

        Returns:
            list[Home]: List of Home objects.

        Raises:
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        await self.ensure_token_valid()
        session = await self.get_client()
        homes: list[Home] = []
        for backend in BACKENDS:
            homes.extend(await self._get_backend_homes(session, backend))
        return homes

    async def _get_backend_homes(
        self, session: aiohttp.ClientSession, backend: Backend
    ) -> list[Home]:
        """Read the homes of one backend and tag them with it."""
        url = f"{self.config.base_url_for(backend.key)}/api/homes"
        async with session.get(url, headers=self.headers) as response:
            response.raise_for_status()
            homes_data = await response.json()
            items = homes_data.get(
                "item", homes_data if isinstance(homes_data, list) else []
            )
            homes: list[Home] = []
            for h in items:
                home = Home(
                    id=str(h.get("id", "")),
                    name=str(h.get("name", "")),
                    shared=bool(h.get("shared", False)),
                    number_of_devices=int(h.get("numberOfDevices", 0)),
                    external_id=str(h.get("externalId", "")),
                    number_of_activities=int(h.get("numberOfActivities", 0)),
                )
                home.url = str(h.get("url", home.url))
                home.devices_url = str(h.get("devicesUrl", home.devices_url))
                home.events_url = str(h.get("eventsUrl", home.events_url))
                home.invites_url = str(h.get("invitesUrl", home.invites_url))
                home.time_zone = h.get("timeZone", home.time_zone)
                home.active_mode = h.get("activeMode", home.active_mode)
                home.modes = h.get("modes", home.modes)
                home.members = h.get("members", home.members)
                home.vendor_ids = h.get("vendorIds", home.vendor_ids)
                home.backend = backend.key
                homes.append(home)
            return homes

    @handle_api_errors("get devices")
    async def get_devices(self, home: Home) -> list[Device]:
        """
        Get devices for the selected home.

        Args:
            home: The Home object to get devices for.

        Returns:
            list[Device]: List of Device objects.

        Raises:
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        await self.ensure_token_valid()
        url = f"{self.config.home_url(home)}/devices"
        session = await self.get_client()
        async with session.get(url, headers=self.headers) as response:
            response.raise_for_status()
            devices_data = await response.json()
            devices: list[Device] = []
            for d in devices_data.get("item", []):
                # Philips/Tuya releases have used several names for the OTA
                # component versions. Preserve all common spellings without
                # making the public model depend on one response revision.
                mcu_version = d.get("mcuVersion") or d.get("mcu_version")
                wifi_version = d.get("wifiVersion") or d.get("wifi_version")
                firmware = d.get("firmware") if isinstance(d.get("firmware"), dict) else {}
                ota = d.get("ota") if isinstance(d.get("ota"), dict) else {}
                mcu_version = mcu_version or firmware.get("mcuVersion") or firmware.get("mcu")
                wifi_version = wifi_version or firmware.get("wifiVersion") or firmware.get("wifi")
                mcu_version = mcu_version or ota.get("mcuVersion") or ota.get("mcu")
                wifi_version = wifi_version or ota.get("wifiVersion") or ota.get("wifi")
                device = Device(
                    id=str(d.get("id", "")),
                    name=str(d.get("name", "")),
                    product_ctn=d.get("productCtn"),
                    product_id=d.get("productId"),
                    vendor_id=d.get("vendorId"),
                    external_id=d.get("externalId"),
                    url=str(d.get("url", "")),
                    settings_url=str(d.get("settingsUrl", "")),
                    subscription_url=d.get("subscriptionUrl"),
                    mcu_version=str(mcu_version) if mcu_version is not None else None,
                    wifi_version=str(wifi_version) if wifi_version is not None else None,
                    backend=home.backend,
                    mac_address=d.get("macAddress"),
                )
                self._device_backends[device.id] = home.backend
                # The Tuya calls get the Tuya devId (vendorId), not the
                # Philips id, so the backend must be found under both.
                if device.vendor_id:
                    self._device_backends[str(device.vendor_id)] = home.backend
                devices.append(device)
            return devices

    async def get_cloud_device_credentials(
        self, homes: Optional[List[Home]] = None, country_code: str = "1", region: str = "eu"
    ) -> List[Dict[str, Any]]:
        """Retrieve local Tuya credentials using the authenticated Philips login.

        Philips' WebRTC credential endpoint returns the local key; no mobile
        device session is required. Failures are surfaced as an empty
        list so callers can keep cloud-only functionality working.
        """
        if not self.auth.id_token:
            return []
        homes = homes if homes is not None else await self.get_homes()
        device_ids: List[str] = []
        for home in homes:
            for device in await self.get_devices(home):
                if device.vendor_id:
                    device_ids.append(str(device.vendor_id))
        if not device_ids:
            return []
        credentials, error = await get_tuya_credentials_from_philips(
            self.auth.id_token,
            device_ids,
            country_code=country_code,
            region=region,
        )
        if error:
            _LOGGER.warning("Unable to retrieve Tuya credentials from Philips: %s", error)
        return credentials

    def configure_tuya_credentials(self, credentials: Dict[str, Any]) -> bool:
        """Attach a local Tuya client from credentials returned by Philips."""
        if TuyaClient is None:
            return False
        required = (credentials.get("device_id"), credentials.get("local_key"), credentials.get("ip"))
        if not all(required):
            return False
        self.tuya_client = TuyaClient(
            client_id=str(credentials["device_id"]),
            ip=str(credentials["ip"]),
            local_key=str(credentials["local_key"]),
            version=float(credentials.get("version", DeviceConstants.DEFAULT_TUYA_VERSION)),
        )
        return True

    @handle_api_errors("get mode devices")
    async def get_mode_devices(self, home: Home) -> list[ModeDevice]:
        """
        Get mode devices for the selected home.

        Args:
            home: The Home object to get mode devices for.

        Returns:
            list[ModeDevice]: List of ModeDevice objects.

        Raises:
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        await self.ensure_token_valid()
        url = f"{self.config.home_url(home)}/modes/home/devices"
        session = await self.get_client()
        async with session.get(url, headers=self.headers) as response:
            response.raise_for_status()
            mode_devices_data = await response.json()
            mode_devices = [
                ModeDevice(id=md["id"], name=md["name"], settings=md["settings"])
                for md in mode_devices_data.get("item", [])
            ]
            return mode_devices

    @handle_api_errors("update device settings")
    async def update_device_settings(
        self, home: Home, device_id: str, settings: dict
    ) -> bool:
        """
        Update the settings for a device.

        Args:
            home: The Home object containing the device.
            device_id: The device ID to update.
            settings: Dictionary of settings to update.

        Returns:
            bool: True if update was successful (HTTP 200 or 204), False otherwise.

        Raises:
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        await self.ensure_token_valid()
        url = (
            f"{self.config.home_url(home)}/modes/home/devices/{device_id}"
        )

        headers = {
            **self.headers,
            "Content-Type": "application/json; charset=UTF-8",
        }

        payload = {"settings": settings}
        session = await self.get_client()
        async with session.patch(url, headers=headers, json=payload) as response:
            if response.status in (HTTPStatus.OK, HTTPStatus.NO_CONTENT):
                _LOGGER.info("Device %s settings updated successfully.", device_id)
                return True

            text = await response.text()
            _LOGGER.error("Failed to update device settings: %s", text)
            response.raise_for_status()
        return False

    @handle_api_errors("get device settings")
    async def get_settings(self, home: Home, device_id: str) -> dict:
        """
        Get the settings for a device.

        Args:
            home: The Home object containing the device.
            device_id: The device ID to get settings for.

        Returns:
            dict: Simplified settings dictionary.

        Raises:
            PetsSeriesValidationError: If device is not found.
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        mode_devices = await self.get_mode_devices(home)
        for md in mode_devices:
            if md.id == device_id:
                simplified_settings = {
                    key: value["value"] for key, value in md.settings.items()
                }
                _LOGGER.debug(
                    "Simplified settings for device %s: %s",
                    device_id,
                    simplified_settings,
                )
                return simplified_settings
        _LOGGER.warning("No settings found for device %s", device_id)
        raise PetsSeriesValidationError(f"Device with ID {device_id} not found")

    async def set_mode_setting(
        self, home: Home, device_id: str, key: str, value: bool
    ) -> bool:
        """
        Set one switch of the home mode of a device.

        The keys are the ones ``get_settings`` returns. A Pet Series feeder
        has ``device_active``, ``record_video_motion`` and
        ``push_notification_motion``. A HomeID feeder also has a
        ``push_notification_*`` switch for each feeder notification.

        Returns:
            bool: True if the backend answered HTTP 204.
        """
        return await self.update_device_settings(
            home, device_id, {key: {"value": bool(value)}}
        )

    async def power_off_device(self, home: Home, device_id: str) -> bool:
        """
        Power off a device.
        """
        _LOGGER.info("Powering off device %s", device_id)
        return await self.set_mode_setting(home, device_id, "device_active", False)

    async def power_on_device(self, home: Home, device_id: str) -> bool:
        """
        Power on a device.
        """
        _LOGGER.info("Powering on device %s", device_id)
        return await self.set_mode_setting(home, device_id, "device_active", True)

    async def disable_motion_notifications(self, home: Home, device_id: str) -> bool:
        """
        Disable motion notifications for a device.
        """
        _LOGGER.info("Disabling motion notifications for device %s", device_id)
        return await self.set_mode_setting(
            home, device_id, "push_notification_motion", False
        )

    async def enable_motion_notifications(self, home: Home, device_id: str) -> bool:
        """
        Enable motion notifications for a device.
        """
        _LOGGER.info("Enabling motion notifications for device %s", device_id)
        return await self.set_mode_setting(
            home, device_id, "push_notification_motion", True
        )

    async def toggle_motion_notifications(self, home: Home, device_id: str) -> bool:
        """
        Toggle motion notifications for a device.

        Args:
            home: The Home object containing the device.
            device_id: The device ID to toggle notifications for.

        Returns:
            bool: True if successful, False if device not found.

        Raises:
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        try:
            current_settings = await self.get_settings(home, device_id)
        except PetsSeriesValidationError as e:
            _LOGGER.error("Device not found: %s", e)
            return False
        new_value = not current_settings.get("push_notification_motion", False)
        _LOGGER.info(
            "Toggling motion notifications for device %s to %s", device_id, new_value
        )
        return await self.update_device_settings(
            home, device_id, {"push_notification_motion": {"value": new_value}}
        )

    async def toggle_device_power(self, home: Home, device_id: str) -> bool:
        """
        Toggle the power state of a device.

        Args:
            home: The Home object containing the device.
            device_id: The device ID to toggle power for.

        Returns:
            bool: True if successful, False if device not found.

        Raises:
            PetsSeriesAPIError: If the API request fails.
            PetsSeriesNetworkError: If a network error occurs.
        """
        try:
            current_settings = await self.get_settings(home, device_id)
        except PetsSeriesValidationError as e:
            _LOGGER.error("Device not found: %s", e)
            return False
        new_value = not current_settings.get("device_active", False)
        _LOGGER.info("Toggling power for device %s to %s", device_id, new_value)
        return await self.update_device_settings(
            home, device_id, {"device_active": {"value": new_value}}
        )

    async def __aenter__(self):
        await self.get_client()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    # Tuya methods
    def get_tuya_status(self) -> Optional[Dict[str, Any]]:
        """
        Get the status of the Tuya device.

        Returns:
            Optional[Dict[str, Any]]:
                The Tuya device status if TuyaClient is initialized, else None.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_status()
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def set_tuya_value(self, dp_code: str, value: Any) -> bool:
        """
        Set a value on the Tuya device.

        Args:
            dp_code (str): The DP code to set.
            value (Any): The value to set.

        Returns:
            bool: True if successful, False otherwise.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.set_value(dp_code, value)
            except TuyaError as e:
                _LOGGER.error("Failed to set Tuya device value: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def device_backend(self, device_id: str) -> Backend:
        """Return the backend (Philips app) that holds this device."""
        return backend_for(self._device_backends.get(device_id))

    @property
    def _tuya_mobile(self) -> Optional[TuyaMobileClient]:
        """The Pet Series app's Tuya client, for callers written before HomeID."""
        tuya = self._tuya_sessions.get(PET_SERIES.key)
        return tuya.client if tuya else None

    async def tuya_session(
        self, device_id: str, country_code: Optional[str] = None
    ) -> TuyaSession:
        """Return the logged-in Tuya session of the app that holds this device."""
        backend = self.device_backend(device_id)
        async with self._tuya_lock:
            tuya = self._tuya_sessions.get(backend.key)
            if tuya is None:
                tuya = await self._tuya_login(backend, country_code)
            return tuya

    async def _tuya_action(
        self,
        action: str,
        payload: Dict[str, Any],
        *,
        device_id: str,
        version: str = "1.0",
        country_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Call a Tuya mobile action in the session of the device's own app.

        Logging in on every call trips Tuya's daily login cap
        (USER_SESSION_LIMIT), so each app keeps one session and re-logs in only
        when it is missing or has expired. A login is never retried on a
        rate-limit error, which would only make it worse.
        """
        if not self.auth.id_token:
            return {}
        backend = self.device_backend(device_id)
        async with self._tuya_lock:
            tuya = self._tuya_sessions.get(backend.key)
            if tuya is None:
                tuya = await self._tuya_login(backend, country_code)
            try:
                return await tuya.client._call(action, payload, version=version)
            except Exception as err:  # noqa: BLE001 - inspect message to decide retry
                message = str(err)
                if "LIMIT" in message.upper():
                    raise
                # Likely an expired session: re-login once and retry.
                _LOGGER.debug(
                    "Tuya action %s (%s) failed (%s); re-logging in once",
                    action,
                    backend.key,
                    message,
                )
                tuya = await self._tuya_login(backend, country_code, force=True)
                return await tuya.client._call(action, payload, version=version)

    async def _tuya_login(
        self, backend: Backend, country_code: Optional[str] = None, *, force: bool = False
    ) -> TuyaSession:
        """(Re)establish one app's cached Tuya session from the Philips token.

        country_code is the Tuya thirdLogin countryCode. Without it the
        backend's own value applies, then the client's tuya_country_code,
        and without those tuya_mobile uses PETSERIES_TUYA_COUNTRY_CODE, then "1".
        """
        old = self._tuya_sessions.pop(backend.key, None)
        if old is not None:
            if not force:
                self._tuya_sessions[backend.key] = old
                return old
            await old.http.close()
        # Make sure the Philips id_token is current before the (rare) login.
        await self.ensure_token_valid()
        http = aiohttp.ClientSession()
        try:
            client = TuyaMobileClient(build_signer(backend), http)
            data = await client.login_with_philips_token(
                self.auth.id_token,
                country_code or backend.tuya_country_code or self.tuya_country_code or None,
            )
        except BaseException:
            await http.close()
            raise
        partner = data.get("partnerIdentity") if isinstance(data, dict) else None
        tuya = TuyaSession(
            backend=backend,
            client=client,
            http=http,
            partner_id=str(partner or backend.partner_id),
        )
        self._tuya_sessions[backend.key] = tuya
        return tuya

    async def get_cloud_device_status(self, device_id: str) -> Dict[str, Any]:
        """Read device DPs through the Philips/Tuya cloud channel."""
        if not self.auth.id_token:
            return {}
        result = await self._tuya_action(
            "s.m.dev.dp.get", {"devId": device_id, "gwId": device_id}, device_id=device_id
        )
        if isinstance(result, dict) and isinstance(result.get("result"), dict):
            nested = result["result"]
            return nested.get("dps", nested)
        return result if isinstance(result, dict) else {}

    async def get_cloud_device_definition(self, device_id: str) -> Dict[str, Any]:
        """Read the Tuya device metadata and DP schema without changing state."""
        if not self.auth.id_token:
            return {}
        result = await self._tuya_action(
            "thing.m.device.get", {"devId": device_id}, device_id=device_id
        )
        if isinstance(result, dict) and isinstance(result.get("result"), dict):
            return result["result"]
        return result if isinstance(result, dict) else {}

    async def get_cloud_webrtc_config(self, device_id: str) -> Dict[str, Any]:
        """Read the live Tuya WebRTC/P2P signaling config for a camera.

        Uses ``thing.m.ipc.rtc.config.get``, the read-only mobile endpoint the
        app calls before opening a stream.  Returns the signaling parameters a
        WebRTC->RTSP bridge needs (``motoId``, ``auth``, ``p2pConfig`` with the
        current STUN/TURN ICE servers, ``skill``, ``supportsWebrtc``).  These
        rotate periodically (note the ``expire`` in ``p2pConfig``), so they must
        be fetched fresh rather than hardcoded.  Contains credential material;
        never log or expose it as an entity state.
        """
        if not self.auth.id_token:
            return {}
        result = await self._tuya_action(
            "thing.m.ipc.rtc.config.get", {"devId": device_id}, device_id=device_id
        )
        if isinstance(result, dict) and isinstance(result.get("result"), dict):
            return result["result"]
        return result if isinstance(result, dict) else {}

    async def get_cloud_firmware_info(self, device_id: str) -> list[Dict[str, Any]]:
        """Read Tuya OTA metadata without starting an update.

        The mobile SDK uses ``thing.m.device.upgrade.info`` v1.2.  The
        response contains UpgradeInfoBean records, including type, version,
        currentVersion, upgradeStatus and (only when authorized/available)
        the signed package metadata.
        """
        if not self.auth.id_token:
            return []
        result = await self._tuya_action(
            "thing.m.device.upgrade.info", {"devId": device_id}, device_id=device_id, version="1.2"
        )
        if isinstance(result, dict):
            value = result.get("result", result)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                for key in ("list", "data", "upgradeInfo"):
                    if isinstance(value.get(key), list):
                        return [item for item in value[key] if isinstance(item, dict)]
        return []

    async def get_product_firmware_info(
        self, product_key: str, device_id: str
    ) -> list[Dict[str, Any]]:
        """Read product-level OTA metadata through the mobile SDK endpoint."""
        if not self.auth.id_token or not product_key:
            return []
        result = await self._tuya_action(
            "s.m.upgrade.info",
            {"productKey": product_key, "devId": device_id},
            device_id=device_id,
            version="2.0",
        )
        if isinstance(result, dict):
            value = result.get("result", result)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                for key in ("list", "data", "upgradeInfo"):
                    if isinstance(value.get(key), list):
                        return [item for item in value[key] if isinstance(item, dict)]
        return []

    async def download_firmware_package(
        self, upgrade: Dict[str, Any], destination: str, *, max_bytes: int = 512 * 1024 * 1024
    ) -> str:
        """Download an OTA artifact for offline inspection; never install it."""
        url = upgrade.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("OTA record does not contain an HTTPS download URL")
        expected_size = int(upgrade.get("fileSize") or 0)
        if expected_size and expected_size > max_bytes:
            raise ValueError("OTA artifact exceeds the configured size limit")
        session = await self.get_client()
        digest = hashlib.md5()
        total = 0
        with open(destination, "wb") as output:
            async with session.get(url) as response:
                response.raise_for_status()
                async for chunk in response.content.iter_chunked(1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("OTA artifact exceeds the configured size limit")
                    output.write(chunk)
                    digest.update(chunk)
        if expected_size and total != expected_size:
            raise ValueError(f"OTA size mismatch: expected {expected_size}, got {total}")
        expected_md5 = str(upgrade.get("md5") or "").lower()
        if expected_md5 and digest.hexdigest().lower() != expected_md5:
            raise ValueError("OTA MD5 verification failed")
        return destination

    async def publish_cloud_dps(self, device_id: str, dps: Dict[str, Any]) -> bool:
        """Write device DPs through the Philips/Tuya cloud channel."""
        if not self.auth.id_token:
            return False
        result = await self._tuya_action(
            "thing.m.device.dp.publish",
            {"devId": device_id, "gwId": device_id, "dps": json.dumps(dps, separators=(",", ":"))},
            device_id=device_id,
        )
        if result.get("success") is False or result.get("errorCode") or result.get("errorMsg"):
            raise RuntimeError(
                "Tuya DP publish failed: "
                f"{result.get('errorCode') or 'unknown'} {result.get('errorMsg') or ''}".strip()
            )
        return True

    async def publish_cloud_dps_once(self, device_id: str, dps: Dict[str, Any]) -> None:
        """Write device DPs, and send the command at most once.

        :meth:`publish_cloud_dps` sends a command again after any error, also
        after a timeout. That is right for a setting, but a feed command that
        arrives twice feeds twice.

        Raises:
            CommandNotSentError: The device did not get the command. It is safe
                to try again.
            Exception: Any other error leaves open whether the device got it.
        """
        try:
            session = await self.tuya_session(device_id)
        except Exception as err:
            raise CommandNotSentError(f"no Tuya session: {err}") from err
        payload = {
            "devId": device_id,
            "gwId": device_id,
            "dps": json.dumps(dps, separators=(",", ":")),
        }
        try:
            result = await session.client._call(
                "thing.m.device.dp.publish", payload, version="1.0"
            )
        except (RuntimeError, aiohttp.ClientConnectorError) as err:
            # RuntimeError: the cloud answered with an error. ConnectorError: the
            # command never left.
            raise CommandNotSentError(str(err)) from err
        if isinstance(result, dict) and (
            result.get("success") is False or result.get("errorCode") or result.get("errorMsg")
        ):
            raise CommandNotSentError(f"{result.get('errorCode')} {result.get('errorMsg')}")

    async def get_voice_recordings(self, device_id: str) -> list[VoiceRecording]:
        """List the meal voice recordings of a feeder.

        The app reads them with ``tuya.m.audio.by.code.get`` and the code
        ``FeederVoice``. The backend setting ``feeder_voice_audio_id`` holds
        the id of the recording that the feeder plays.
        """
        if not self.auth.id_token:
            return []
        result = await self._tuya_action(
            "tuya.m.audio.by.code.get",
            {"devId": device_id, "code": "FeederVoice"},
            device_id=device_id,
        )
        value = result.get("result") if isinstance(result, dict) else None
        items = value.get("audioInfoVOList") if isinstance(value, dict) else None
        return [VoiceRecording.from_dict(item) for item in items or [] if isinstance(item, dict)]

    async def play_voice(self, device_id: str) -> bool:
        """Play the meal voice on the feeder, as the app's test button does.

        The app writes ``{"208": "0"}`` (feed_voice_record) for this.
        """
        return await self.publish_cloud_dps(device_id, {"208": "0"})

    def toggle_tuya_switch(self, dp_code: str) -> bool:
        """
        Toggle a boolean switch on the Tuya device.

        Args:
            dp_code (str): The DP code to toggle.

        Returns:
            bool: True if successful, False otherwise.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.toggle_switch(dp_code)
            except TuyaError as e:
                _LOGGER.error("Failed to toggle Tuya device switch: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def set_flip(self) -> bool:
        """
        Flip the basic switch on the Tuya device.

        Returns:
            bool: True if successful, False otherwise.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.toggle_switch("flip")
            except TuyaError as e:
                _LOGGER.error("Failed to flip the Tuya device switch: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_flip(self) -> Optional[Dict[str, Any]]:
        """
        Get the status of the Tuya device.

        Returns:
            Optional[Dict[str, Any]]: The Tuya device status if TuyaClient is initialized, else None.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("flip")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def set_osd(self) -> bool:
        """
        Flip the OSD switch on the Tuya device.

        Returns:
            bool: True if successful, False otherwise.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.toggle_switch("osd")
            except TuyaError as e:
                _LOGGER.error("Failed to flip the Tuya device switch: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_osd(self) -> Optional[Dict[str, Any]]:
        """
        Get the OSD status of the Tuya device.

        Returns:
            Optional[Dict[str, Any]]: The Tuya device status if TuyaClient is initialized, else None.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("osd")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def set_private(self) -> bool:
        """
        Flip the private switch on the Tuya device.

        Returns:
            bool: True if successful, False otherwise.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.toggle_switch("private")
            except TuyaError as e:
                _LOGGER.error("Failed to flip the Tuya device switch: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_private(self) -> Optional[Dict[str, Any]]:
        """
        Get the private status of the Tuya device.

        Returns:
            Optional[Dict[str, Any]]: The Tuya device status if TuyaClient is initialized, else None.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("private")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def set_motion_sensitivity(self, value: str) -> bool:
        """
        Set the motion sensitivity on the Tuya device.
        [0, 1, 2]

        Returns:
            bool: True if successful, False otherwise.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.set_value("motion_sensitivity", value)
            except TuyaError as e:
                _LOGGER.error("Failed to set the Tuya device value: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_motion_sensitivity(self) -> Optional[Dict[str, Any]]:
        """
        Get the motion sensitivity status of the Tuya device.

        Returns:
            Optional[Dict[str, Any]]:
                The Tuya device status if TuyaClient is initialized, else None.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("motion_sensitivity")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def set_nightvision_level(self, value: str) -> bool:
        """
        Set the night vision level on the Tuya device.
        [0, 1, 2]

        Returns:
            bool: True if successful, False otherwise.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.set_value("nightvision", value)
            except TuyaError as e:
                _LOGGER.error("Failed to set the Tuya device value: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_nightvision_level(self) -> Optional[Dict[str, Any]]:
        """
        Get the night vision level status of the Tuya device.

        Returns:
            Optional[Dict[str, Any]]: The Tuya device status if TuyaClient is initialized, else None.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("nightvision")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def set_motion_switch(self) -> bool:
        """
        Flip the motion switch on the Tuya device.

        Returns:
            bool: True if successful, False otherwise.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.toggle_switch("motion_switch")
            except TuyaError as e:
                _LOGGER.error("Failed to flip the Tuya device switch: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_motion_switch(self) -> Optional[Dict[str, Any]]:
        """
        Get the motion switch status of the Tuya device.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("motion_switch")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def set_anti_flicker_level(self, value: str) -> bool:
        """
        Set the anti-flicker level on the Tuya device.
        [0, 1, 2]
        """
        if self.tuya_client:
            try:
                return self.tuya_client.set_value("anti_flicker", value)
            except TuyaError as e:
                _LOGGER.error("Failed to set the Tuya device value: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_anti_flicker_level(self) -> Optional[Dict[str, Any]]:
        """
        Get the anti-flicker level status of the Tuya device.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("anti_flicker")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def feed_num(self, value: int) -> bool:
        """
        Feed the specified number of times.
        0 - 20
        """
        if self.tuya_client:
            try:
                return self.tuya_client.set_value("feed_num", value)
            except TuyaError as e:
                _LOGGER.error("Failed to set the Tuya device value: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def set_device_volume(self, value: int) -> bool:
        """
        Set the device volume on the Tuya device.
        1 - 100
        """
        if self.tuya_client:
            try:
                return self.tuya_client.set_value("device_volume", value)
            except TuyaError as e:
                _LOGGER.error("Failed to set the Tuya device value: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_device_volume(self) -> Optional[Dict[str, Any]]:
        """
        Get the device volume status of the Tuya device.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("device_volume")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None

    def feed_abnormal(self, value: int) -> bool:
        """
        Set the feed abnormal value on the Tuya device.
        0 - 255
        """
        if self.tuya_client:
            try:
                return self.tuya_client.set_value("feed_abnormal", value)
            except TuyaError as e:
                _LOGGER.error("Failed to set the Tuya device value: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def set_food_weight(self, value: int) -> bool:
        """
        Set the food weight on the Tuya device.
        0 - 100
        """
        if self.tuya_client:
            try:
                return self.tuya_client.set_value("food_weight", value)
            except TuyaError as e:
                _LOGGER.error("Failed to set the Tuya device value: %s", e)
                return False
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return False

    def get_food_weight(self) -> Optional[Dict[str, Any]]:
        """
        Get the food weight status of the Tuya device.
        """
        if self.tuya_client:
            try:
                return self.tuya_client.get_value("food_weight")
            except TuyaError as e:
                _LOGGER.error("Failed to get Tuya device status: %s", e)
                return None
        else:
            _LOGGER.warning("TuyaClient is not initialized.")
            return None
