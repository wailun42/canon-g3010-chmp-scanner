import struct

import pytest
from fake_printer import SAMPLE_JPEG

import chmp_scan

FAKE_HOST = "fake-printer"
CLIENT_TIMEOUT_SECONDS = 5
SCAN_PARAM_HEADER_SIZE = 16
SCAN_PARAM_LENGTH_OFFSET = 14
SCAN_PARAM_LENGTH = 0x38
SCAN_PARAM_COLOR_MODE_OFFSET = SCAN_PARAM_HEADER_SIZE + 0x1C
SCAN_PARAM_BIT_DEPTH_OFFSET = SCAN_PARAM_HEADER_SIZE + 0x1D
COLOR_MODE_AND_DEPTH = bytes([0x08, 24])
GRAY_MODE_AND_DEPTH = bytes([0x04, 8])
EXPECTED_CLEANUP = ["abort_session", "xml", "handshake"]
EXPECTED_SESSION_COMMANDS = [
    "handshake",
    "handshake",
    "xml",
    "capability",
    "xml",
    "xml",
    "start_session",
    "capability",
    "scan_param",
    "scan_start",
]
EXPECTED_STAGES = [
    chmp_scan.STAGE_CONNECTING,
    chmp_scan.STAGE_PREPARING,
    chmp_scan.STAGE_SCANNING,
    chmp_scan.STAGE_RECEIVING,
]
SPLIT_PARTS_BEYOND_OLD_BLOCK_CAP = 250
OLD_BLOCK_CAP = 200


def run_scan(**scan_options):
    """Scan the fake printer and return (jpeg_bytes, progress_events)."""
    events = []
    jpeg = chmp_scan.scan(FAKE_HOST, timeout=CLIENT_TIMEOUT_SECONDS, on_progress=events.append, **scan_options)

    return jpeg, events


def collapse_repeats(items):
    collapsed = []

    for item in items:
        if not collapsed or collapsed[-1] != item:
            collapsed.append(item)

    return collapsed


def split_into_parts(data, part_count):
    step = -(-len(data) // part_count)

    return tuple(data[start : start + step] for start in range(0, len(data), step))


def interleave_empty_blocks(parts):
    interleaved = [block for part in parts for block in (part, b"")]

    return tuple(interleaved[:-1])


def scan_param_command(printer):
    return printer.commands_named("scan_param")[0]


class TestHappyPath:
    def test_returns_image_byte_identical(self, start_printer):
        start_printer()

        jpeg, _events = run_scan()

        assert jpeg == SAMPLE_JPEG

    def test_sends_commands_in_protocol_order(self, start_printer):
        printer = start_printer()

        run_scan()

        names = printer.command_names
        status_and_read = names[len(EXPECTED_SESSION_COMMANDS) : -len(EXPECTED_CLEANUP)]
        assert names[: len(EXPECTED_SESSION_COMMANDS)] == EXPECTED_SESSION_COMMANDS
        assert collapse_repeats(status_and_read) == ["status", "dimensions", "read_image"]
        assert names[-len(EXPECTED_CLEANUP) :] == EXPECTED_CLEANUP

    def test_reports_stages_in_order(self, start_printer):
        start_printer()

        _jpeg, events = run_scan()

        assert collapse_repeats([event.stage for event in events]) == EXPECTED_STAGES

    def test_bytes_received_increases_while_receiving(self, start_printer):
        start_printer()

        jpeg, events = run_scan()

        received = [event.bytes_received for event in events if event.stage == chmp_scan.STAGE_RECEIVING]
        assert received
        assert received == sorted(set(received))
        assert received[0] > 0
        assert received[-1] <= len(jpeg)

    def test_receiving_chunks_rebuild_the_whole_jpeg(self, start_printer):
        start_printer()

        jpeg, events = run_scan()

        streamed = b"".join(event.chunk for event in events if event.stage == chmp_scan.STAGE_RECEIVING)
        assert streamed == jpeg

    def test_every_request_carries_chmp_version_and_alternates_post_get(self, start_printer):
        printer = start_printer()

        run_scan()

        methods = [request_line.split()[0] for request_line, _headers in printer.requests]
        assert methods == ["POST", "GET"] * (len(methods) // 2)
        assert all(headers["x-chmp-version"] == "1.4.0" for _line, headers in printer.requests)


class TestChunkedTransfer:
    def test_decodes_chunked_responses(self, start_printer):
        start_printer(chunked_transfer=True)

        jpeg, _events = run_scan()

        assert jpeg == SAMPLE_JPEG


class TestScanParameters:
    def test_color_scan_uses_color_mode(self, start_printer):
        printer = start_printer()

        run_scan(grayscale=False)

        param = scan_param_command(printer)
        assert param[SCAN_PARAM_COLOR_MODE_OFFSET : SCAN_PARAM_BIT_DEPTH_OFFSET + 1] == COLOR_MODE_AND_DEPTH

    def test_grayscale_scan_uses_gray_mode(self, start_printer):
        printer = start_printer()

        run_scan(grayscale=True)

        param = scan_param_command(printer)
        assert param[SCAN_PARAM_COLOR_MODE_OFFSET : SCAN_PARAM_BIT_DEPTH_OFFSET + 1] == GRAY_MODE_AND_DEPTH

    @pytest.mark.parametrize("grayscale", [False, True])
    def test_scan_param_has_declared_length_and_zero_checksum(self, start_printer, grayscale):
        printer = start_printer()

        run_scan(grayscale=grayscale)

        param = scan_param_command(printer)
        declared_length = struct.unpack(">H", param[SCAN_PARAM_LENGTH_OFFSET:SCAN_PARAM_HEADER_SIZE])[0]
        assert declared_length == SCAN_PARAM_LENGTH
        assert len(param) == SCAN_PARAM_HEADER_SIZE + SCAN_PARAM_LENGTH
        assert sum(param[SCAN_PARAM_HEADER_SIZE:]) & 0xFF == 0

    def test_dpi_is_encoded_in_scan_param(self, start_printer):
        printer = start_printer()
        dpi = 600

        run_scan(dpi=dpi)

        dpi_offset = SCAN_PARAM_HEADER_SIZE + 0x08
        encoded_dpi = struct.unpack(">H", scan_param_command(printer)[dpi_offset : dpi_offset + 2])[0]
        assert encoded_dpi == dpi | 0x8000


class TestFailures:
    def test_scan_param_nak_raises_and_still_cleans_up(self, start_printer):
        printer = start_printer(reject_scan_params=True)

        with pytest.raises(RuntimeError, match="ScanParam3 failed"):
            run_scan()

        assert printer.command_names[-len(EXPECTED_CLEANUP) :] == EXPECTED_CLEANUP

    def test_busy_at_start_session_raises_printer_busy_and_cleans_up(self, start_printer):
        printer = start_printer(busy_on_start_session=True)

        with pytest.raises(chmp_scan.PrinterBusyError):
            run_scan()

        assert printer.command_names[-len(EXPECTED_CLEANUP) :] == EXPECTED_CLEANUP
        assert "scan_param" not in printer.command_names

    def test_truncated_read_image_block_raises_and_returns_nothing(self, start_printer):
        printer = start_printer(truncated_block_index=1)

        with pytest.raises(RuntimeError, match="truncated image block"):
            run_scan()

        assert printer.command_names[-len(EXPECTED_CLEANUP) :] == EXPECTED_CLEANUP

    def test_non_jpeg_data_raises(self, start_printer):
        start_printer(image_chunks=(b"this is not a jpeg",))

        with pytest.raises(RuntimeError, match="not a JPEG"):
            run_scan()


class TestBusyStatusRetry:
    def test_busy_then_ready_succeeds(self, start_printer):
        printer = start_printer(busy_status_polls=3)

        jpeg, _events = run_scan()

        assert jpeg == SAMPLE_JPEG
        assert printer.status_poll_count > 3

    def test_busy_polls_do_not_report_scanning_stage(self, start_printer):
        start_printer(busy_status_polls=2, scanning_status_polls=0)

        _jpeg, events = run_scan()

        stages = [event.stage for event in events]
        assert chmp_scan.STAGE_SCANNING not in stages


class TestLongTransfers:
    def test_more_than_old_block_cap_with_empty_blocks_succeeds(self, start_printer):
        parts = split_into_parts(SAMPLE_JPEG, SPLIT_PARTS_BEYOND_OLD_BLOCK_CAP)
        printer = start_printer(image_chunks=interleave_empty_blocks(parts))

        jpeg, _events = run_scan()

        assert jpeg == SAMPLE_JPEG
        assert len(printer.commands_named("read_image")) > OLD_BLOCK_CAP


class TestCommandLine:
    def test_main_writes_file_and_returns_zero(self, start_printer, tmp_path):
        start_printer()
        output_path = tmp_path / "scan.jpg"

        exit_code = chmp_scan.main(
            ["--host", FAKE_HOST, "--dpi", "300", "--out", str(output_path), "--timeout", str(CLIENT_TIMEOUT_SECONDS)]
        )

        assert exit_code == 0
        assert output_path.read_bytes() == SAMPLE_JPEG

    def test_main_gray_flag_requests_gray_scan(self, start_printer, tmp_path):
        printer = start_printer()
        output_path = tmp_path / "gray.jpg"

        chmp_scan.main(["--host", FAKE_HOST, "--gray", "--out", str(output_path)])

        param = scan_param_command(printer)
        assert param[SCAN_PARAM_COLOR_MODE_OFFSET : SCAN_PARAM_BIT_DEPTH_OFFSET + 1] == GRAY_MODE_AND_DEPTH

    def test_main_does_not_write_file_when_scan_fails(self, start_printer, tmp_path):
        start_printer(image_chunks=(b"not a jpeg",))
        output_path = tmp_path / "scan.jpg"

        with pytest.raises(RuntimeError):
            chmp_scan.main(["--host", FAKE_HOST, "--out", str(output_path)])

        assert not output_path.exists()
