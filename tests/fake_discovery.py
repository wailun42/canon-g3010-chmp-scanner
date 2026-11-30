from collections.abc import Callable

from chmp_web.discovery import DiscoveredPrinter

G3010 = DiscoveredPrinter(
    id="uuid:00000000-0000-1000-8000-00183b09c05b", name="Canon G3010 series", host="192.168.0.16", tested=True
)
G4010 = DiscoveredPrinter(
    id="uuid:00000000-0000-1000-8000-00183b09c0aa", name="Canon G4010 series", host="192.168.0.23", tested=False
)


class FakeDiscovery:
    """An in-memory PrinterDiscovery: no network; tests add and remove printers directly."""

    def __init__(self, *printers: DiscoveredPrinter, searching: bool = False):
        self.found = list(printers)
        self.searching = searching
        self.started = False
        self.stopped = False
        self.refresh_count = 0
        self.on_settled: Callable[[FakeDiscovery], None] | None = None

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def refresh(self) -> None:
        self.refresh_count += 1
        self.searching = True

    def printers(self) -> list[DiscoveredPrinter]:
        return list(self.found)

    def is_searching(self) -> bool:
        return self.searching

    def wait_until_settled(self) -> None:
        if self.on_settled is not None:
            self.on_settled(self)

        self.searching = False
