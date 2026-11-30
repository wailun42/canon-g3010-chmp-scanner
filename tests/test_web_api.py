import asyncio
import json
import threading
import time
from datetime import datetime

import pytest
from fake_discovery import FakeDiscovery
from fastapi.testclient import TestClient

from chmp_scan import STAGE_RECEIVING, STAGE_SCANNING, PrinterBusyError, ScanProgress
from chmp_web.app import create_app, stream_events
from chmp_web.config import Settings
from chmp_web.jobs import STATE_DONE, STATE_ERROR, STATE_IDLE, STATE_RUNNING, ScanManager
from chmp_web.printers import ResolvedPrinter
from chmp_web.storage import ScanStorage

FAKE_JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4 + b"\xff\xd9"
PRINTER_HOST = "10.0.0.99"
PRINTER_NAME = "Canon G3010 series"
WAIT_TIMEOUT_SECONDS = 5
WAIT_STEP_SECONDS = 0.01


def fake_scan(host, *, dpi, grayscale, on_progress):
    on_progress(ScanProgress(STAGE_SCANNING))
    on_progress(ScanProgress(STAGE_RECEIVING, len(FAKE_JPEG)))
    return FAKE_JPEG


def failing_scan(exc):
    def scan(host, *, dpi, grayscale, on_progress):
        raise exc

    return scan


def make_client(tmp_path, scan_func=fake_scan):
    settings = Settings(
        printer_host=PRINTER_HOST, scans_dir=tmp_path, port=0, state_file=tmp_path / "chmp-printer.json"
    )
    return TestClient(create_app(settings, scan_func=scan_func, discovery=FakeDiscovery()))


def wait_until_finished(client):
    manager = client.app.state.manager
    deadline = time.monotonic() + WAIT_TIMEOUT_SECONDS

    while manager.snapshot.state == STATE_RUNNING:
        if time.monotonic() > deadline:
            raise AssertionError("scan did not finish in time")

        time.sleep(WAIT_STEP_SECONDS)

    return manager.snapshot


def test_start_scan_saves_file_and_lists_it(tmp_path):
    client = make_client(tmp_path)

    response = client.post("/api/scans", json={"dpi": 300, "color": "color"})

    assert response.status_code == 202
    scan_id = response.json()["id"]
    assert wait_until_finished(client).state == STATE_DONE
    assert (tmp_path / f"{scan_id}.jpg").read_bytes() == FAKE_JPEG
    listed = client.get("/api/scans").json()["scans"]
    assert [scan["id"] for scan in listed] == [scan_id]
    assert listed[0]["dpi"] == 300
    assert listed[0]["color"] == "color"
    assert listed[0]["size_bytes"] == len(FAKE_JPEG)
    assert listed[0]["download_url"] == f"/api/scans/{scan_id}/image?download=1"


def test_gray_request_passes_grayscale_to_scan(tmp_path):
    calls = []

    def recording_scan(host, *, dpi, grayscale, on_progress):
        calls.append((host, dpi, grayscale))
        return FAKE_JPEG

    client = make_client(tmp_path, recording_scan)
    client.post("/api/scans", json={"dpi": 600, "color": "gray"})
    wait_until_finished(client)

    assert calls == [(PRINTER_HOST, 600, True)]


def test_list_is_newest_first(tmp_path):
    storage = ScanStorage(tmp_path)
    older = storage.new_id(datetime(2026, 11, 30, 9, 0, 0), 150, "gray")
    newer = storage.new_id(datetime(2026, 11, 30, 14, 2, 15), 300, "color")
    storage.save(older, FAKE_JPEG)
    storage.save(newer, FAKE_JPEG)
    (tmp_path / "not-a-scan.jpg").write_bytes(FAKE_JPEG)

    scans = make_client(tmp_path).get("/api/scans").json()["scans"]

    assert [scan["id"] for scan in scans] == [newer, older]
    assert scans[0]["created_at"] == "2026-11-30T14:02:15"


def test_second_scan_while_running_returns_409(tmp_path):
    release = threading.Event()

    def blocking_scan(host, *, dpi, grayscale, on_progress):
        release.wait(WAIT_TIMEOUT_SECONDS)
        return FAKE_JPEG

    client = make_client(tmp_path, blocking_scan)
    assert client.post("/api/scans", json={"dpi": 300, "color": "color"}).status_code == 202

    response = client.post("/api/scans", json={"dpi": 300, "color": "color"})

    assert response.status_code == 409
    assert response.json() == {"detail": "Já existe um scan em andamento"}
    release.set()
    assert wait_until_finished(client).state == STATE_DONE


@pytest.mark.parametrize("body", [{"dpi": 200, "color": "color"}, {"dpi": 300, "color": "sepia"}, {"dpi": 300}])
def test_invalid_scan_request_returns_422(tmp_path, body):
    assert make_client(tmp_path).post("/api/scans", json=body).status_code == 422


@pytest.mark.parametrize(
    ("exc", "expected", "expected_code"),
    [
        (PrinterBusyError("StartSession: busy"), "Impressora ocupada, tente de novo em instantes", "busy"),
        (ConnectionRefusedError("refused"), f"Impressora em {PRINTER_HOST} não respondeu", "unreachable"),
        (RuntimeError("ScanParam3 failed"), "Falha no scan: ScanParam3 failed", "failed"),
    ],
)
def test_scan_errors_become_portuguese_messages(tmp_path, exc, expected, expected_code):
    client = make_client(tmp_path, failing_scan(exc))
    client.post("/api/scans", json={"dpi": 300, "color": "color"})

    snapshot = wait_until_finished(client)

    assert snapshot.state == STATE_ERROR
    assert snapshot.error == expected
    assert snapshot.error_code == expected_code


def test_timeout_after_connecting_reports_printer_stopped(tmp_path):
    def stalling_scan(host, *, dpi, grayscale, on_progress):
        on_progress(ScanProgress(STAGE_SCANNING))
        raise TimeoutError("timed out")

    client = make_client(tmp_path, stalling_scan)
    client.post("/api/scans", json={"dpi": 300, "color": "color"})

    assert wait_until_finished(client).error == "A impressora parou de responder durante o scan"


def test_non_jpeg_result_is_not_saved(tmp_path):
    def garbage_scan(host, *, dpi, grayscale, on_progress):
        return b"not a jpeg"

    client = make_client(tmp_path, garbage_scan)
    client.post("/api/scans", json={"dpi": 300, "color": "color"})

    assert wait_until_finished(client).state == STATE_ERROR
    assert list(tmp_path.iterdir()) == []


def test_image_download_and_inline(tmp_path):
    storage = ScanStorage(tmp_path)
    scan_id = storage.new_id(datetime(2026, 11, 30, 14, 2, 15), 300, "color")
    storage.save(scan_id, FAKE_JPEG)
    client = make_client(tmp_path)

    inline = client.get(f"/api/scans/{scan_id}/image")
    download = client.get(f"/api/scans/{scan_id}/image?download=1")

    assert inline.status_code == 200
    assert inline.headers["content-type"] == "image/jpeg"
    assert inline.content == FAKE_JPEG
    assert "attachment" not in inline.headers.get("content-disposition", "")
    assert download.headers["content-disposition"] == f'attachment; filename="{scan_id}.jpg"'


def test_delete_scan(tmp_path):
    storage = ScanStorage(tmp_path)
    scan_id = storage.new_id(datetime(2026, 11, 30, 14, 2, 15), 300, "color")
    storage.save(scan_id, FAKE_JPEG)
    client = make_client(tmp_path)

    assert client.delete(f"/api/scans/{scan_id}").status_code == 204
    assert client.delete(f"/api/scans/{scan_id}").status_code == 404
    assert client.get("/api/scans").json() == {"scans": []}


@pytest.mark.parametrize("scan_id", ["..%2F..%2Fetc%2Fpasswd", "20261130-140215-300dpi-sepia", "missing"])
def test_invalid_or_missing_id_returns_404(tmp_path, scan_id):
    client = make_client(tmp_path)

    assert client.get(f"/api/scans/{scan_id}/image").status_code == 404
    assert client.delete(f"/api/scans/{scan_id}").status_code == 404


def test_index_serves_page(tmp_path):
    response = make_client(tmp_path).get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")


def test_event_stream_sends_snapshot_then_progress(tmp_path):
    manager = ScanManager(fake_scan, ScanStorage(tmp_path), lambda: ResolvedPrinter(PRINTER_NAME, PRINTER_HOST))

    async def collect_until_done():
        events = stream_events(manager, threading.Event())
        received = [json.loads((await anext(events)).removeprefix("data: "))]
        manager.start(300, "color")

        while received[-1]["state"] != STATE_DONE:
            received.append(json.loads((await anext(events)).removeprefix("data: ")))

        await events.aclose()
        return received

    received = asyncio.run(asyncio.wait_for(collect_until_done(), WAIT_TIMEOUT_SECONDS))

    assert received[0]["state"] == STATE_IDLE
    assert received[0]["printer_name"] is None
    assert received[1]["state"] == STATE_RUNNING
    assert {event["printer_name"] for event in received[1:]} == {PRINTER_NAME}
    assert received[1]["stage"] == "connecting"
    assert [event["stage"] for event in received[2:4]] == [STAGE_SCANNING, STAGE_RECEIVING]
    assert received[-1]["bytes_received"] == len(FAKE_JPEG)
    assert manager._subscriptions == set()


def test_scans_are_numbered_sequentially_and_failures_leave_no_gap(tmp_path):
    outcomes = iter([FAKE_JPEG, RuntimeError("ScanParam3 failed"), FAKE_JPEG])

    def scripted_scan(host, *, dpi, grayscale, on_progress):
        outcome = next(outcomes)

        if isinstance(outcome, Exception):
            raise outcome

        return outcome

    client = make_client(tmp_path, scripted_scan)
    numbers = []

    for _ in range(3):
        client.post("/api/scans", json={"dpi": 300, "color": "color"})
        numbers.append(wait_until_finished(client).number)

    listed = client.get("/api/scans").json()["scans"]

    assert numbers == [1, 2, 2]
    assert sorted(scan["number"] for scan in listed) == [1, 2]
    assert all(scan["id"].endswith(f"-n{scan['number']}") for scan in listed)


def test_scan_saved_before_numbering_has_no_number(tmp_path):
    storage = ScanStorage(tmp_path)
    storage.save(storage.new_id(datetime(2026, 11, 30, 9, 0, 0), 150, "gray"), FAKE_JPEG)

    scans = make_client(tmp_path).get("/api/scans").json()["scans"]

    assert scans[0]["number"] is None
    assert storage.next_number() == 1


def test_static_fonts_are_served(tmp_path):
    response = make_client(tmp_path).get("/static/fonts/barlow-condensed-600.woff2")

    assert response.status_code == 200
    assert response.content[:4] == b"wOF2"


def test_event_stream_ends_when_server_stops(tmp_path):
    manager = ScanManager(fake_scan, ScanStorage(tmp_path), lambda: ResolvedPrinter(PRINTER_NAME, PRINTER_HOST))
    stopping = threading.Event()

    async def drain():
        events = stream_events(manager, stopping)
        await anext(events)
        stopping.set()
        return [event async for event in events]

    remaining = asyncio.run(asyncio.wait_for(drain(), WAIT_TIMEOUT_SECONDS))

    assert remaining == []
    assert manager._subscriptions == set()


def test_live_image_streams_bytes_while_the_scan_runs(tmp_path):
    first_half, second_half = FAKE_JPEG[:500], FAKE_JPEG[500:]
    first_sent = threading.Event()
    release = threading.Event()

    def streaming_scan(host, *, dpi, grayscale, on_progress):
        on_progress(ScanProgress(STAGE_RECEIVING, len(first_half), chunk=first_half))
        first_sent.set()
        release.wait(WAIT_TIMEOUT_SECONDS)
        on_progress(ScanProgress(STAGE_RECEIVING, len(FAKE_JPEG), chunk=second_half))
        return FAKE_JPEG

    client = make_client(tmp_path, streaming_scan)
    scan_id = client.post("/api/scans", json={"dpi": 300, "color": "color"}).json()["id"]
    assert first_sent.wait(WAIT_TIMEOUT_SECONDS)

    with client.stream("GET", f"/api/scans/current/image?id={scan_id}") as response:
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        chunks = response.iter_bytes()
        received = next(chunks)
        assert received == first_half
        release.set()
        received += b"".join(chunks)

    assert received == FAKE_JPEG
    assert wait_until_finished(client).state == STATE_DONE


def test_live_image_of_an_unknown_scan_is_404(tmp_path):
    client = make_client(tmp_path)

    assert client.get("/api/scans/current/image?id=nope").status_code == 404
