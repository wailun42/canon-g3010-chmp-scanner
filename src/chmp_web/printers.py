"""Which printer a scan goes to: the chosen printer, its persistence and the per-scan resolution rules."""

import ipaddress
import json
import logging
import os
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .discovery import DiscoveredPrinter, PrinterDiscovery

logger = logging.getLogger(__name__)

REACHABILITY_TIMEOUT_SECONDS = 3
ID_PREFIX_MANUAL = "manual"
ID_PREFIX_CONFIG = "config"
HOSTNAME_LABEL = r"(?!-)[A-Za-z0-9-]{1,63}(?<!-)"
HOSTNAME_PATTERN = re.compile(rf"^{HOSTNAME_LABEL}(\.{HOSTNAME_LABEL})*$")

ReachabilityCheck = Callable[[str], bool]


@dataclass(frozen=True)
class SelectedPrinter:
    """What the state file keeps: the chosen printer and the last address it was seen at."""

    id: str
    name: str
    last_host: str
    manual: bool


@dataclass(frozen=True)
class PrinterEntry:
    id: str
    name: str
    host: str
    tested: bool
    online: bool
    manual: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class PrinterListing:
    selected: str | None
    pinned_by_config: bool
    searching: bool
    printers: list[PrinterEntry]

    def to_dict(self) -> dict:
        return {
            "selected": self.selected,
            "pinned_by_config": self.pinned_by_config,
            "searching": self.searching,
            "printers": [printer.to_dict() for printer in self.printers],
        }


@dataclass(frozen=True)
class ResolvedPrinter:
    name: str
    host: str


class NoPrinterError(Exception):
    """No printer can be chosen for a scan: none found, or several found and none selected."""


class UnknownPrinterError(Exception):
    def __init__(self, printer_id: str):
        super().__init__(f"unknown printer id {printer_id!r}")


class InvalidHostError(Exception):
    def __init__(self, host: str):
        super().__init__(f"{host!r} is not an IPv4 address or a hostname")


class PrinterNotAnsweringError(Exception):
    def __init__(self, host: str):
        super().__init__(f"nothing answered HTTP at {host}")
        self.host = host


def http_answers(host: str) -> bool:
    """True when `http://<host>/` returns any HTTP response (an error status still proves a web server)."""
    try:
        with urllib.request.urlopen(f"http://{host}/", timeout=REACHABILITY_TIMEOUT_SECONDS):
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


def is_valid_host(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        return HOSTNAME_PATTERN.fullmatch(host) is not None

    return True


class PrinterStateStore:
    """The chosen printer, persisted as a small JSON file written atomically."""

    def __init__(self, path: Path):
        self._path = path

    def load(self) -> SelectedPrinter | None:
        try:
            content = json.loads(self._path.read_text(encoding="utf-8"))
            return SelectedPrinter(**content)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError):
            logger.exception("ignoring unreadable printer state file %s", self._path)
            return None

    def save(self, selected: SelectedPrinter) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self._path.with_name(f"{self._path.name}.tmp")
        temporary_path.write_text(json.dumps(asdict(selected)), encoding="utf-8")
        os.replace(temporary_path, self._path)


class PrinterDirectory:
    """Merges discovery, the saved choice, the config pin and manual entries into one view of the printers."""

    def __init__(
        self,
        discovery: PrinterDiscovery,
        store: PrinterStateStore,
        pinned_host: str | None = None,
        reachability_check: ReachabilityCheck = http_answers,
    ):
        self._discovery = discovery
        self._store = store
        self._pinned_host = pinned_host
        self._reachability_check = reachability_check
        self._lock = threading.RLock()
        self._selected = store.load()
        self._manual_online: dict[str, bool] = {}

    @property
    def pinned_by_config(self) -> bool:
        return self._pinned_host is not None

    def start(self) -> None:
        self._discovery.start()
        self._recheck_manual_in_background()

    def stop(self) -> None:
        self._discovery.stop()

    def refresh(self) -> None:
        self._discovery.refresh()
        self._recheck_manual_in_background()

    def listing(self) -> PrinterListing:
        with self._lock:
            entries = self._entries()

            return PrinterListing(
                selected=self._selected_id(),
                pinned_by_config=self.pinned_by_config,
                searching=self._discovery.is_searching(),
                printers=list(entries.values()),
            )

    def select(self, printer_id: str) -> None:
        with self._lock:
            entry = self._entries().get(printer_id)

            if entry is None:
                raise UnknownPrinterError(printer_id)

            self._selected = SelectedPrinter(entry.id, entry.name, entry.host, entry.manual)
            self._store.save(self._selected)

    def add_by_host(self, host: str) -> None:
        """Validate, check that something answers HTTP there, then save it as the chosen printer."""
        if not is_valid_host(host):
            raise InvalidHostError(host)

        if not self._reachability_check(host):
            raise PrinterNotAnsweringError(host)

        with self._lock:
            self._manual_online[host] = True
            self._selected = SelectedPrinter(f"{ID_PREFIX_MANUAL}:{host}", manual_name(host), host, manual=True)
            self._store.save(self._selected)

    def resolve(self) -> ResolvedPrinter:
        """Apply the resolution rules for one scan; raises NoPrinterError when no printer can be chosen."""
        if self._pinned_host is not None:
            return self._resolve_pinned(self._pinned_host)

        self._wait_for_discovery_if_needed()

        with self._lock:
            if self._selected is not None:
                return self._resolve_selected(self._selected)

            return self._resolve_only_candidate()

    def _entries(self) -> dict[str, PrinterEntry]:
        entries = {printer.id: discovered_entry(printer) for printer in self._discovery.printers()}

        if self._pinned_host is not None:
            pinned = self._pinned_entry(self._pinned_host)
            entries = {pinned.id: pinned, **entries}
        elif self._selected is not None and self._selected.id not in entries:
            entries[self._selected.id] = self._offline_selected_entry(self._selected)

        return entries

    def _selected_id(self) -> str | None:
        if self._pinned_host is not None:
            return f"{ID_PREFIX_CONFIG}:{self._pinned_host}"

        return self._selected.id if self._selected is not None else None

    def _pinned_entry(self, host: str) -> PrinterEntry:
        advertised = self._discovered_at(host)
        name = advertised.name if advertised is not None else manual_name(host)

        return PrinterEntry(
            id=f"{ID_PREFIX_CONFIG}:{host}",
            name=name,
            host=host,
            tested=advertised.tested if advertised is not None else False,
            online=advertised is not None,
            manual=False,
        )

    def _offline_selected_entry(self, selected: SelectedPrinter) -> PrinterEntry:
        online = self._manual_online.get(selected.last_host, False) if selected.manual else False

        return PrinterEntry(selected.id, selected.name, selected.last_host, False, online, selected.manual)

    def _discovered_at(self, host: str) -> DiscoveredPrinter | None:
        return next((printer for printer in self._discovery.printers() if printer.host == host), None)

    def _discovered_by_id(self, printer_id: str) -> DiscoveredPrinter | None:
        return next((printer for printer in self._discovery.printers() if printer.id == printer_id), None)

    def _resolve_pinned(self, host: str) -> ResolvedPrinter:
        advertised = self._discovered_at(host)

        return ResolvedPrinter(advertised.name if advertised is not None else manual_name(host), host)

    def _resolve_selected(self, selected: SelectedPrinter) -> ResolvedPrinter:
        advertised = self._discovered_by_id(selected.id)

        if advertised is None:
            return ResolvedPrinter(selected.name, selected.last_host)

        if advertised.host != selected.last_host:
            self._selected = SelectedPrinter(selected.id, advertised.name, advertised.host, selected.manual)
            self._store.save(self._selected)

        return ResolvedPrinter(advertised.name, advertised.host)

    def _resolve_only_candidate(self) -> ResolvedPrinter:
        candidates = self._discovery.printers()

        if len(candidates) != 1:
            raise NoPrinterError(f"{len(candidates)} printers found and none selected")

        only = candidates[0]
        self._selected = SelectedPrinter(only.id, only.name, only.host, manual=False)
        self._store.save(self._selected)

        return ResolvedPrinter(only.name, only.host)

    def _wait_for_discovery_if_needed(self) -> None:
        """Right after startup or a refresh the answer may still be arriving; give it its search window."""
        with self._lock:
            selected = self._selected

        if selected is not None and (selected.manual or self._discovered_by_id(selected.id) is not None):
            return

        self._discovery.wait_until_settled()

    def _recheck_manual_in_background(self) -> None:
        with self._lock:
            selected = self._selected

        if selected is None or not selected.manual:
            return

        threading.Thread(target=self._recheck_manual, args=(selected.last_host,), daemon=True).start()

    def _recheck_manual(self, host: str) -> None:
        answered = self._reachability_check(host)

        with self._lock:
            self._manual_online[host] = answered


def manual_name(host: str) -> str:
    return f"Impressora em {host}"


def discovered_entry(printer: DiscoveredPrinter) -> PrinterEntry:
    return PrinterEntry(printer.id, printer.name, printer.host, printer.tested, online=True, manual=False)
