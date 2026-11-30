"""Finds Canon printers on the local network through mDNS/DNS-SD (the `_ipp._tcp` service)."""

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from zeroconf import IPVersion, ServiceBrowser, ServiceStateChange, Zeroconf

logger = logging.getLogger(__name__)

IPP_SERVICE_TYPE = "_ipp._tcp.local."
IPP_SERVICE_SUFFIX = f".{IPP_SERVICE_TYPE}"
SEARCH_WINDOW_SECONDS = 2.0
SERVICE_INFO_TIMEOUT_MILLISECONDS = 3000
CANON_MARKER = "canon"
TESTED_MODEL_MARKER = "G3010"

TXT_MANUFACTURER = "usb_MFG"
TXT_MODEL = "usb_MDL"
TXT_TYPE = "ty"
TXT_UUID = "UUID"

ID_PREFIX_UUID = "uuid"
ID_PREFIX_MDNS = "mdns"


@dataclass(frozen=True)
class DiscoveredPrinter:
    id: str
    name: str
    host: str
    tested: bool


class PrinterDiscovery(Protocol):
    """What the rest of the server needs from a discovery source; tests plug in a fake one."""

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def refresh(self) -> None:
        """Ask the network again and open a new search window."""

    def printers(self) -> list[DiscoveredPrinter]: ...

    def is_searching(self) -> bool: ...

    def wait_until_settled(self) -> None:
        """Block until the current search window closes (returns at once when none is open)."""


def decode_txt(properties: Mapping[bytes, bytes | None]) -> dict[str, str]:
    return {
        key.decode("utf-8", "replace"): (value or b"").decode("utf-8", "replace") for key, value in properties.items()
    }


def looks_like_canon(instance_name: str, txt: Mapping[str, str]) -> bool:
    candidates = (txt.get(TXT_MANUFACTURER, ""), txt.get(TXT_TYPE, ""), instance_name)

    return any(CANON_MARKER in candidate.lower() for candidate in candidates)


def printer_identity(instance_name: str, txt: Mapping[str, str]) -> str:
    uuid = txt.get(TXT_UUID)

    if uuid:
        return f"{ID_PREFIX_UUID}:{uuid}"

    return f"{ID_PREFIX_MDNS}:{instance_name}"


def canon_printer_from_service(
    service_name: str, properties: Mapping[bytes, bytes | None], hosts: list[str]
) -> DiscoveredPrinter | None:
    """Build a printer from an `_ipp._tcp` announcement, or None when it is not a Canon with an IPv4 address."""
    instance_name = service_name.removesuffix(IPP_SERVICE_SUFFIX)
    txt = decode_txt(properties)

    if not hosts or not looks_like_canon(instance_name, txt):
        return None

    model = txt.get(TXT_MODEL) or txt.get(TXT_TYPE, "")

    return DiscoveredPrinter(
        id=printer_identity(instance_name, txt),
        name=txt.get(TXT_TYPE) or instance_name,
        host=hosts[0],
        tested=TESTED_MODEL_MARKER in model,
    )


class ZeroconfDiscovery:
    """Keeps a thread-safe registry of the Canon printers currently advertised on the LAN."""

    def __init__(
        self,
        search_window_seconds: float = SEARCH_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._search_window_seconds = search_window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._by_service_name: dict[str, DiscoveredPrinter] = {}
        self._search_ends_at = 0.0
        self._zeroconf: Zeroconf | None = None
        self._browser: ServiceBrowser | None = None

    def start(self) -> None:
        try:
            self._zeroconf = Zeroconf()
        except OSError:
            logger.exception("mDNS discovery could not start; use CHMP_PRINTER_HOST or add the printer by IP")
            return

        self._browse()

    def stop(self) -> None:
        self._cancel_browser()

        if self._zeroconf is not None:
            self._zeroconf.close()
            self._zeroconf = None

    def refresh(self) -> None:
        if self._zeroconf is None:
            return

        self._cancel_browser()
        self._browse()

    def printers(self) -> list[DiscoveredPrinter]:
        with self._lock:
            return list(self._by_service_name.values())

    def is_searching(self) -> bool:
        return self._seconds_until_search_ends() > 0

    def wait_until_settled(self) -> None:
        remaining = self._seconds_until_search_ends()

        if remaining > 0:
            time.sleep(remaining)

    def _browse(self) -> None:
        with self._lock:
            self._search_ends_at = self._clock() + self._search_window_seconds

        self._browser = ServiceBrowser(self._zeroconf, IPP_SERVICE_TYPE, handlers=[self._on_service_change])

    def _cancel_browser(self) -> None:
        if self._browser is not None:
            self._browser.cancel()
            self._browser = None

    def _seconds_until_search_ends(self) -> float:
        with self._lock:
            return self._search_ends_at - self._clock()

    def _on_service_change(
        self, zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange
    ) -> None:
        if state_change is ServiceStateChange.Removed:
            self._forget(name)
            return

        self._learn(zeroconf, service_type, name)

    def _forget(self, service_name: str) -> None:
        with self._lock:
            self._by_service_name.pop(service_name, None)

    def _learn(self, zeroconf: Zeroconf, service_type: str, service_name: str) -> None:
        info = zeroconf.get_service_info(service_type, service_name, timeout=SERVICE_INFO_TIMEOUT_MILLISECONDS)

        if info is None:
            logger.warning("no details received for mDNS service %s", service_name)
            return

        printer = canon_printer_from_service(service_name, info.properties, info.parsed_addresses(IPVersion.V4Only))

        if printer is None:
            return

        with self._lock:
            self._by_service_name[service_name] = printer

        logger.info("printer %s at %s (%s)", printer.name, printer.host, printer.id)
