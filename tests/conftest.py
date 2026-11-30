import socket

import pytest
from fake_printer import LOCALHOST, FakePrinter, PrinterBehavior

import chmp_scan


@pytest.fixture(autouse=True)
def instant_status_polling(monkeypatch):
    monkeypatch.setattr(chmp_scan, "STATUS_POLL_INTERVAL_SECONDS", 0)


@pytest.fixture
def start_printer(monkeypatch):
    """Factory: start_printer(**behavior) runs a fake printer and points the client at it."""
    printers = []
    real_create_connection = socket.create_connection

    def start(**behavior_options):
        printer = FakePrinter(PrinterBehavior(**behavior_options))
        printers.append(printer)

        def connect_to_fake(_address, timeout=None):
            return real_create_connection((LOCALHOST, printer.port), timeout=timeout)

        monkeypatch.setattr(chmp_scan.socket, "create_connection", connect_to_fake)

        return printer

    yield start

    for printer in printers:
        printer.close()
