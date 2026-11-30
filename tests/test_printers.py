import json
import threading
import time

import pytest
from fake_discovery import G3010, G4010, FakeDiscovery
from fastapi.testclient import TestClient

from chmp_scan import ScanProgress
from chmp_web.app import create_app
from chmp_web.config import Settings
from chmp_web.discovery import canon_printer_from_service
from chmp_web.jobs import STATE_DONE, STATE_ERROR, STATE_RUNNING, ScanAlreadyRunningError, ScanManager
from chmp_web.printers import NoPrinterError, ResolvedPrinter
from chmp_web.storage import ScanStorage

FAKE_JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 4 + b"\xff\xd9"
PINNED_HOST = "10.0.0.99"
MANUAL_HOST = "192.168.0.50"
WAIT_TIMEOUT_SECONDS = 5
WAIT_STEP_SECONDS = 0.01

G3010_SERVICE_NAME = "Canon G3010 series._ipp._tcp.local."
G3010_TXT = {
    b"txtvers": b"1",
    b"rp": b"ipp/print",
    b"ty": b"Canon G3010 series",
    b"product": b"(Canon G3010 series)",
    b"usb_MFG": b"Canon",
    b"usb_MDL": b"G3010 series",
    b"UUID": b"00000000-0000-1000-8000-00183b09c05b",
    b"Scan": b"T",
}

scanned_hosts: list[str] = []


def recording_scan(host, *, dpi, grayscale, on_progress):
    on_progress(ScanProgress("scanning"))
    scanned_hosts.append(host)
    return FAKE_JPEG


@pytest.fixture(autouse=True)
def reset_called_hosts():
    scanned_hosts.clear()


def make_client(tmp_path, discovery, *, pinned_host=None, reachable=True, scan_func=recording_scan):
    settings = Settings(
        printer_host=pinned_host, scans_dir=tmp_path / "scans", port=0, state_file=tmp_path / "chmp-printer.json"
    )
    app = create_app(settings, scan_func=scan_func, discovery=discovery, reachability_check=lambda _host: reachable)

    return TestClient(app)


def start_scan(client):
    return client.post("/api/scans", json={"dpi": 150, "color": "color"})


def wait_until_finished(client):
    manager = client.app.state.manager
    deadline = time.monotonic() + WAIT_TIMEOUT_SECONDS

    while manager.snapshot.state == STATE_RUNNING:
        if time.monotonic() > deadline:
            raise AssertionError("scan did not finish in time")

        time.sleep(WAIT_STEP_SECONDS)

    return manager.snapshot


def saved_state(tmp_path):
    return json.loads((tmp_path / "chmp-printer.json").read_text())


def test_real_g3010_announcement_becomes_a_tested_printer():
    printer = canon_printer_from_service(G3010_SERVICE_NAME, G3010_TXT, ["192.168.0.16"])

    assert printer == G3010


def test_announcement_without_uuid_is_identified_by_instance_name():
    txt = {key: value for key, value in G3010_TXT.items() if key != b"UUID"}

    printer = canon_printer_from_service(G3010_SERVICE_NAME, txt, ["192.168.0.16"])

    assert printer is not None
    assert printer.id == "mdns:Canon G3010 series"


def test_other_canon_model_is_not_tested():
    txt = {**G3010_TXT, b"ty": b"Canon G4010 series", b"usb_MDL": b"G4010 series"}

    printer = canon_printer_from_service("Canon G4010 series._ipp._tcp.local.", txt, ["192.168.0.23"])

    assert printer is not None
    assert printer.tested is False


def test_canon_is_recognised_by_name_when_manufacturer_is_missing():
    printer = canon_printer_from_service("Canon TS3300 series._ipp._tcp.local.", {b"rp": b"ipp/print"}, ["10.0.0.4"])

    assert printer is not None
    assert printer.name == "Canon TS3300 series"


def test_other_brands_and_hostless_announcements_are_ignored():
    brother = {b"ty": b"Brother HL-L2350DW", b"usb_MFG": b"Brother"}

    assert canon_printer_from_service("Brother._ipp._tcp.local.", brother, ["10.0.0.5"]) is None
    assert canon_printer_from_service(G3010_SERVICE_NAME, G3010_TXT, []) is None


def test_pinned_host_is_used_even_when_printers_are_advertised(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(G3010, G4010), pinned_host=PINNED_HOST)

    start_scan(client)
    wait_until_finished(client)

    assert scanned_hosts == [PINNED_HOST]
    listing = client.get("/api/printers").json()
    assert listing["pinned_by_config"] is True
    assert listing["selected"] == f"config:{PINNED_HOST}"
    assert not (tmp_path / "chmp-printer.json").exists()


def test_selected_and_advertised_printer_uses_current_ip_and_updates_saved_host(tmp_path):
    discovery = FakeDiscovery(G3010, G4010)
    client = make_client(tmp_path, discovery)
    client.put("/api/printers/selected", json={"id": G3010.id})
    moved = G3010.__class__(G3010.id, G3010.name, "192.168.0.77", True)
    discovery.found = [moved, G4010]

    start_scan(client)
    wait_until_finished(client)

    assert scanned_hosts == ["192.168.0.77"]
    assert saved_state(tmp_path)["last_host"] == "192.168.0.77"


def test_selected_but_not_advertised_printer_uses_last_known_host(tmp_path):
    discovery = FakeDiscovery(G3010)
    client = make_client(tmp_path, discovery)
    client.put("/api/printers/selected", json={"id": G3010.id})
    discovery.found = []

    start_scan(client)
    wait_until_finished(client)

    assert scanned_hosts == [G3010.host]


def test_single_advertised_printer_is_used_and_saved_as_selected(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(G3010))

    response = start_scan(client)
    wait_until_finished(client)

    assert response.status_code == 202
    assert scanned_hosts == [G3010.host]
    assert saved_state(tmp_path) == {"id": G3010.id, "name": G3010.name, "last_host": G3010.host, "manual": False}
    assert client.get("/api/printers").json()["selected"] == G3010.id


@pytest.mark.parametrize("found", [[], [G3010, G4010]])
def test_no_selection_and_zero_or_several_printers_returns_no_printer(tmp_path, found):
    client = make_client(tmp_path, FakeDiscovery(*found))

    response = start_scan(client)

    assert response.status_code == 409
    assert response.json() == {"detail": "Escolha uma impressora", "code": "no_printer"}
    assert client.app.state.manager.snapshot.state != STATE_RUNNING
    assert not (tmp_path / "chmp-printer.json").exists()


def test_scan_waits_for_the_search_window_before_choosing(tmp_path):
    discovery = FakeDiscovery(searching=True)
    discovery.on_settled = lambda fake: fake.found.append(G3010)
    client = make_client(tmp_path, discovery)

    response = start_scan(client)
    wait_until_finished(client)

    assert response.status_code == 202
    assert scanned_hosts == [G3010.host]


def test_scan_does_not_wait_when_the_selected_printer_is_already_visible(tmp_path):
    discovery = FakeDiscovery(G3010)
    client = make_client(tmp_path, discovery)
    client.put("/api/printers/selected", json={"id": G3010.id})
    discovery.searching = True
    discovery.on_settled = lambda _fake: pytest.fail("must not wait")

    start_scan(client)
    wait_until_finished(client)

    assert scanned_hosts == [G3010.host]


def test_selection_survives_an_app_restart(tmp_path):
    first = make_client(tmp_path, FakeDiscovery(G3010, G4010))
    first.put("/api/printers/selected", json={"id": G4010.id})

    restarted = make_client(tmp_path, FakeDiscovery(G3010, G4010))
    start_scan(restarted)
    wait_until_finished(restarted)

    assert restarted.get("/api/printers").json()["selected"] == G4010.id
    assert scanned_hosts == [G4010.host]


def test_chosen_printer_disappearing_does_not_switch_to_another(tmp_path):
    discovery = FakeDiscovery(G3010)
    client = make_client(tmp_path, discovery)
    client.put("/api/printers/selected", json={"id": G3010.id})
    discovery.found = [G4010]

    start_scan(client)
    wait_until_finished(client)

    listing = client.get("/api/printers").json()
    assert scanned_hosts == [G3010.host]
    assert listing["selected"] == G3010.id
    offline = next(printer for printer in listing["printers"] if printer["id"] == G3010.id)
    assert offline["online"] is False
    assert offline["host"] == G3010.host


def test_listing_matches_the_contract(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(G3010))

    listing = client.get("/api/printers").json()

    assert listing == {
        "selected": None,
        "pinned_by_config": False,
        "searching": False,
        "printers": [
            {
                "id": G3010.id,
                "name": "Canon G3010 series",
                "host": "192.168.0.16",
                "tested": True,
                "online": True,
                "manual": False,
            }
        ],
    }


def test_select_changes_the_chosen_printer_and_returns_the_listing(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(G3010, G4010))

    response = client.put("/api/printers/selected", json={"id": G4010.id})

    assert response.status_code == 200
    assert response.json()["selected"] == G4010.id
    assert saved_state(tmp_path)["id"] == G4010.id


def test_select_unknown_printer_returns_404(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(G3010))

    response = client.put("/api/printers/selected", json={"id": "uuid:nope"})

    assert response.status_code == 404
    assert response.json() == {"detail": "Impressora não encontrada"}


def test_select_when_pinned_by_config_returns_409(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(G3010), pinned_host=PINNED_HOST)

    response = client.put("/api/printers/selected", json={"id": G3010.id})

    assert response.status_code == 409
    assert response.json() == {"detail": "A impressora foi definida na configuração do servidor"}


def test_select_and_add_while_scanning_return_409(tmp_path):
    release = threading.Event()

    def blocking_scan(host, *, dpi, grayscale, on_progress):
        release.wait(WAIT_TIMEOUT_SECONDS)
        return FAKE_JPEG

    client = make_client(tmp_path, FakeDiscovery(G3010, G4010), scan_func=blocking_scan)
    client.put("/api/printers/selected", json={"id": G3010.id})
    start_scan(client)

    selected = client.put("/api/printers/selected", json={"id": G4010.id})
    added = client.post("/api/printers", json={"host": MANUAL_HOST})

    release.set()
    wait_until_finished(client)
    expected = {"detail": "Aguarde o scan em andamento terminar"}
    assert (selected.status_code, selected.json()) == (409, expected)
    assert (added.status_code, added.json()) == (409, expected)
    assert saved_state(tmp_path)["id"] == G3010.id


def test_scan_while_running_wins_over_no_printer(tmp_path):
    release = threading.Event()
    resolutions = iter([ResolvedPrinter(G3010.name, G3010.host)])

    def resolve_once_then_fail():
        try:
            return next(resolutions)
        except StopIteration:
            raise NoPrinterError("nothing left") from None

    def blocking_scan(host, *, dpi, grayscale, on_progress):
        release.wait(WAIT_TIMEOUT_SECONDS)
        return FAKE_JPEG

    manager = ScanManager(blocking_scan, ScanStorage(tmp_path), resolve_once_then_fail)
    manager.start(150, "color")

    with pytest.raises(ScanAlreadyRunningError):
        manager.start(150, "color")

    release.set()


def test_add_by_ip_saves_and_selects_the_manual_printer(tmp_path):
    client = make_client(tmp_path, FakeDiscovery())

    response = client.post("/api/printers", json={"host": MANUAL_HOST})

    manual_id = f"manual:{MANUAL_HOST}"
    assert response.status_code == 201
    body = response.json()
    assert body["selected"] == manual_id
    assert body["printers"] == [
        {
            "id": manual_id,
            "name": f"Impressora em {MANUAL_HOST}",
            "host": MANUAL_HOST,
            "tested": False,
            "online": True,
            "manual": True,
        }
    ]
    assert saved_state(tmp_path)["manual"] is True

    start_scan(client)
    wait_until_finished(client)
    assert scanned_hosts == [MANUAL_HOST]


@pytest.mark.parametrize("host", ["http://192.168.0.5", "192.168.0.5:80", "192.168.0.5/", "-bad.local", "a b", ""])
def test_add_by_ip_rejects_invalid_hosts(tmp_path, host):
    client = make_client(tmp_path, FakeDiscovery())

    response = client.post("/api/printers", json={"host": host})

    assert response.status_code == 422
    assert not (tmp_path / "chmp-printer.json").exists()


def test_add_by_hostname_is_accepted(tmp_path):
    client = make_client(tmp_path, FakeDiscovery())

    assert client.post("/api/printers", json={"host": "printer.local"}).status_code == 201


def test_add_by_ip_unreachable_returns_422_and_saves_nothing(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(), reachable=False)

    response = client.post("/api/printers", json={"host": MANUAL_HOST})

    assert response.status_code == 422
    assert response.json() == {"detail": f"Nenhuma impressora respondeu em {MANUAL_HOST}"}
    assert not (tmp_path / "chmp-printer.json").exists()


def test_add_by_ip_when_pinned_returns_409(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(), pinned_host=PINNED_HOST)

    assert client.post("/api/printers", json={"host": MANUAL_HOST}).status_code == 409


def test_refresh_restarts_the_browse_and_reports_searching(tmp_path):
    discovery = FakeDiscovery(G3010)
    client = make_client(tmp_path, discovery)

    response = client.post("/api/printers/refresh")

    assert response.status_code == 202
    assert response.json() == {}
    assert discovery.refresh_count == 1
    assert client.get("/api/printers").json()["searching"] is True


def test_discovery_starts_and_stops_with_the_app(tmp_path):
    discovery = FakeDiscovery()

    with make_client(tmp_path, discovery):
        assert discovery.started is True
        assert discovery.stopped is False

    assert discovery.stopped is True


def test_unreachable_printer_message_uses_its_name(tmp_path):
    def refusing_scan(host, *, dpi, grayscale, on_progress):
        raise ConnectionRefusedError("refused")

    client = make_client(tmp_path, FakeDiscovery(G3010), scan_func=refusing_scan)

    start_scan(client)
    snapshot = wait_until_finished(client)

    assert snapshot.state == STATE_ERROR
    assert snapshot.error == "Canon G3010 series não respondeu"
    assert snapshot.error_code == "unreachable"
    assert snapshot.printer_name == "Canon G3010 series"


def test_successful_scan_keeps_the_printer_name_in_the_snapshot(tmp_path):
    client = make_client(tmp_path, FakeDiscovery(G3010))

    start_scan(client)
    snapshot = wait_until_finished(client)

    assert snapshot.state == STATE_DONE
    assert snapshot.to_dict()["printer_name"] == "Canon G3010 series"


def test_unreadable_state_file_is_treated_as_no_selection(tmp_path):
    (tmp_path / "chmp-printer.json").write_text("{not json")
    client = make_client(tmp_path, FakeDiscovery(G3010))

    response = start_scan(client)
    wait_until_finished(client)

    assert response.status_code == 202
    assert scanned_hosts == [G3010.host]
