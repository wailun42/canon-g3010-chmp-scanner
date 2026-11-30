import contextlib
import logging
import threading
from types import FrameType

import uvicorn

from .app import create_app
from .config import Settings

LISTEN_ON_ALL_INTERFACES = "0.0.0.0"
AUTO_DISCOVERY = "auto-discovery"
# Safety net: streams normally end on Ctrl+C (StreamClosingServer); anything
# still open after this is cancelled so the server never hangs.
GRACEFUL_SHUTDOWN_SECONDS = 2


def run() -> None:
    """Entry point for `uv run web`."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()
    logging.getLogger(__name__).info(
        "printer=%s scans_dir=%s state_file=%s port=%s",
        settings.printer_host or AUTO_DISCOVERY,
        settings.scans_dir.resolve(),
        settings.state_file,
        settings.port,
    )
    app = create_app(settings)
    config = uvicorn.Config(
        app,
        host=LISTEN_ON_ALL_INTERFACES,
        port=settings.port,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    # Same as uvicorn.run: after a normal Ctrl+C shutdown uvicorn re-raises the
    # signal, which surfaces as KeyboardInterrupt; it is not an error.
    with contextlib.suppress(KeyboardInterrupt):
        StreamClosingServer(config, app.state.stop_streams).run()


class StreamClosingServer(uvicorn.Server):
    """Ends the page's event streams as soon as Ctrl+C arrives, so shutdown is clean."""

    def __init__(self, config: uvicorn.Config, stop_streams: threading.Event):
        super().__init__(config)
        self._stop_streams = stop_streams

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._stop_streams.set()
        super().handle_exit(sig, frame)
