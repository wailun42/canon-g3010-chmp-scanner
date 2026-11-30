"""The single current scan job: runs it in a thread and fans snapshots out to SSE subscribers."""

import asyncio
import logging
import threading
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from functools import partial

from chmp_scan import STAGE_CONNECTING, PrinterBusyError, ScanProgress

from .printers import ResolvedPrinter
from .storage import ScanStorage

logger = logging.getLogger(__name__)

STATE_IDLE = "idle"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_ERROR = "error"
GRAY = "gray"
# How long a live-image stream sleeps between checks when no bytes arrive.
LIVE_WAIT_SECONDS = 15

MESSAGE_BUSY = "Impressora ocupada, tente de novo em instantes"
MESSAGE_STOPPED_RESPONDING = "A impressora parou de responder durante o scan"

ERROR_BUSY = "busy"
ERROR_UNREACHABLE = "unreachable"
ERROR_STOPPED = "stopped"
ERROR_FAILED = "failed"

ScanFunc = Callable[..., bytes]
PrinterResolver = Callable[[], ResolvedPrinter]


@dataclass(frozen=True)
class ScanFailure:
    """A machine-readable code (the page picks the recovery hint from it) plus the Portuguese message."""

    code: str
    message: str


@dataclass(frozen=True)
class JobSnapshot:
    state: str = STATE_IDLE
    id: str | None = None
    number: int | None = None
    dpi: int | None = None
    color: str | None = None
    stage: str | None = None
    bytes_received: int = 0
    error: str | None = None
    error_code: str | None = None
    printer_name: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(eq=False)
class Subscription:
    initial: JobSnapshot
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)


class LiveImage:
    """JPEG bytes of the scan in progress, readable by any number of streams while they grow.

    The printer sends a baseline JPEG top to bottom, so a browser fed these bytes as they
    arrive draws the page as the scanner reads it.
    """

    def __init__(self):
        self._condition = threading.Condition()
        self._scan_id: str | None = None
        self._data = bytearray()
        self._finished = True

    def reset(self, scan_id: str) -> None:
        with self._condition:
            self._scan_id = scan_id
            self._data = bytearray()
            self._finished = False
            self._condition.notify_all()

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return

        with self._condition:
            self._data.extend(chunk)
            self._condition.notify_all()

    def finish(self) -> None:
        with self._condition:
            self._finished = True
            self._condition.notify_all()

    def stream(self, scan_id: str) -> Iterator[bytes] | None:
        with self._condition:
            if scan_id != self._scan_id:
                return None

        return self._chunks_from(scan_id)

    def _chunks_from(self, scan_id: str) -> Iterator[bytes]:
        sent = 0

        while True:
            with self._condition:
                self._condition.wait_for(partial(self._has_news, scan_id, sent), timeout=LIVE_WAIT_SECONDS)

                if self._scan_id != scan_id:
                    return

                chunk = bytes(self._data[sent:])
                done = self._finished

            if chunk:
                sent += len(chunk)
                yield chunk

            if done and not chunk:
                return

    def _has_news(self, scan_id: str, sent: int) -> bool:
        return self._scan_id != scan_id or self._finished or len(self._data) > sent


class ScanAlreadyRunningError(Exception):
    """A scan is in progress; the printer only handles one at a time."""


def describe_failure(exc: Exception, stage: str | None, printer_name: str) -> ScanFailure:
    """Translate a scan failure into what the page shows."""
    if isinstance(exc, PrinterBusyError):
        return ScanFailure(ERROR_BUSY, MESSAGE_BUSY)

    if isinstance(exc, OSError) and stage == STAGE_CONNECTING:
        return ScanFailure(ERROR_UNREACHABLE, f"{printer_name} não respondeu")

    if isinstance(exc, OSError):
        return ScanFailure(ERROR_STOPPED, MESSAGE_STOPPED_RESPONDING)

    return ScanFailure(ERROR_FAILED, f"Falha no scan: {exc}")


class ScanManager:
    def __init__(
        self,
        scan_func: ScanFunc,
        storage: ScanStorage,
        resolve_printer: PrinterResolver,
        clock: Callable[[], datetime] = datetime.now,
    ):
        self._scan_func = scan_func
        self._storage = storage
        self._resolve_printer = resolve_printer
        self._clock = clock
        self._lock = threading.Lock()
        self._snapshot = JobSnapshot()
        self._subscriptions: set[Subscription] = set()
        self._live = LiveImage()

    @property
    def snapshot(self) -> JobSnapshot:
        with self._lock:
            return self._snapshot

    def start(self, dpi: int, color: str) -> str:
        """Start a scan in a background thread and return its id.

        Raises ScanAlreadyRunningError first, then NoPrinterError when no printer can be resolved.
        """
        self._raise_if_running(self.snapshot)
        printer = self._resolve_printer()

        with self._lock:
            self._raise_if_running(self._snapshot)
            number = self._storage.next_number()
            scan_id = self._storage.new_id(self._clock(), dpi, color, number)
            running = JobSnapshot(
                state=STATE_RUNNING,
                id=scan_id,
                number=number,
                dpi=dpi,
                color=color,
                stage=STAGE_CONNECTING,
                printer_name=printer.name,
            )
            self._set_snapshot_locked(running)
            self._live.reset(scan_id)

        threading.Thread(target=self._run, args=(scan_id, dpi, color, printer), daemon=True).start()
        return scan_id

    @staticmethod
    def _raise_if_running(snapshot: JobSnapshot) -> None:
        if snapshot.state == STATE_RUNNING:
            raise ScanAlreadyRunningError

    def subscribe(self) -> Subscription:
        """Register an SSE listener; must be called from the event loop that will read the queue."""
        with self._lock:
            subscription = Subscription(initial=self._snapshot, loop=asyncio.get_running_loop())
            self._subscriptions.add(subscription)

        return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        with self._lock:
            self._subscriptions.discard(subscription)

    def live_image(self, scan_id: str) -> Iterator[bytes] | None:
        """Bytes of the scan in progress as they arrive, or None when that scan is not the live one."""
        return self._live.stream(scan_id)

    def _run(self, scan_id: str, dpi: int, color: str, printer: ResolvedPrinter) -> None:
        try:
            self._run_scan(scan_id, dpi, color, printer)
        finally:
            self._live.finish()

    def _run_scan(self, scan_id: str, dpi: int, color: str, printer: ResolvedPrinter) -> None:
        try:
            image = self._scan_func(
                printer.host,
                dpi=dpi,
                grayscale=color == GRAY,
                on_progress=self._on_progress,
            )
            self._storage.save(scan_id, image)
        except Exception as exc:  # every failure must reach the page
            logger.exception("scan %s failed", scan_id)
            failure = describe_failure(exc, self.snapshot.stage, printer.name)
            self._update(state=STATE_ERROR, error=failure.message, error_code=failure.code)
            return

        logger.info("scan %s saved", scan_id)
        self._update(state=STATE_DONE)

    def _on_progress(self, progress: ScanProgress) -> None:
        self._live.append(progress.chunk)
        self._update(stage=progress.stage, bytes_received=progress.bytes_received)

    def _update(self, **changes) -> None:
        with self._lock:
            self._set_snapshot_locked(replace(self._snapshot, **changes))

    def _set_snapshot_locked(self, snapshot: JobSnapshot) -> None:
        self._snapshot = snapshot

        for subscription in list(self._subscriptions):
            self._deliver(subscription, snapshot)

    def _deliver(self, subscription: Subscription, snapshot: JobSnapshot) -> None:
        try:
            subscription.loop.call_soon_threadsafe(subscription.queue.put_nowait, snapshot)
        except RuntimeError:
            # The subscriber's event loop is closed: the client is gone.
            self._subscriptions.discard(subscription)
