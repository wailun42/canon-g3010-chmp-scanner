#!/usr/bin/env python3
"""
Canon CHMP 1.4.0 scan client — reverse-engineered from Canon PRINT app packet
captures (see README.md for the full protocol writeup).

Usage:
    python chmp_scan.py --host <printer-ip> --dpi 300 --out scan.jpg

Library use:
    from chmp_scan import scan
    jpeg_bytes = scan("192.168.0.16", dpi=300, on_progress=print)
"""

import argparse
import contextlib
import itertools
import socket
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

EP = "/canon/ij/command2/port3"

READ_IMAGE_BLOCK_SIZE_64K = 0x20
IMAGE_BLOCK_HEADER_SIZE = 16
END_OF_SCAN_FLAG = 0x20
# High-DPI scans stream hundreds of blocks (many of them empty while the
# carriage is still moving), so the read loop is bounded by time, not count.
READ_IMAGE_IDLE_TIMEOUT_SECONDS = 60
READ_IMAGE_TOTAL_TIMEOUT_SECONDS = 900

STATUS_OK = 0x0606
STATUS_BUSY = 0x1414
STATUS3_STATE_OFFSET = 8
SCAN_STATE_PREPARING = 0x00
SCAN_STATE_SCANNING = 0x02
SCAN_STATE_READY = 0x03
STATUS_POLL_INTERVAL_SECONDS = 0.5
SCAN_READY_TIMEOUT_SECONDS = 180

JPEG_START_OF_IMAGE = b"\xff\xd8"
DEFAULT_DPI = 300
DEFAULT_TIMEOUT_SECONDS = 30.0

STAGE_CONNECTING = "connecting"
STAGE_PREPARING = "preparing"
STAGE_SCANNING = "scanning"
STAGE_RECEIVING = "receiving"
STAGE_BY_SCAN_STATE = {SCAN_STATE_PREPARING: STAGE_PREPARING, SCAN_STATE_SCANNING: STAGE_SCANNING}

XML_MODE_SHIFT_BLANK = b'<?xml version="1.0" encoding="utf-8" ?><cmd xmlns:ivec="http://www.canon.com/ns/cmd/2008/07/common/" xmlns:vcn="http://www.canon.com/ns/cmd/2008/07/canon/"><ivec:contents><ivec:operation>VendorCmd</ivec:operation><ivec:param_set servicetype="scan"><ivec:jobID> </ivec:jobID><vcn:ijoperation>ModeShift</vcn:ijoperation><vcn:ijmode>1</vcn:ijmode></ivec:param_set></ivec:contents></cmd>'  # noqa: E501
XML_START_JOB = b'<?xml version="1.0" encoding="utf-8" ?><cmd xmlns:ivec="http://www.canon.com/ns/cmd/2008/07/common/"><ivec:contents><ivec:operation>StartJob</ivec:operation><ivec:param_set servicetype="scan"><ivec:jobID>00000001</ivec:jobID><ivec:bidi>1</ivec:bidi></ivec:param_set></ivec:contents></cmd>'  # noqa: E501
XML_MODE_SHIFT = b'<?xml version="1.0" encoding="utf-8" ?><cmd xmlns:ivec="http://www.canon.com/ns/cmd/2008/07/common/" xmlns:vcn="http://www.canon.com/ns/cmd/2008/07/canon/"><ivec:contents><ivec:operation>VendorCmd</ivec:operation><ivec:param_set servicetype="scan"><ivec:jobID>00000001</ivec:jobID><vcn:ijoperation>ModeShift</vcn:ijoperation><vcn:ijmode>1</vcn:ijmode></ivec:param_set></ivec:contents></cmd>'  # noqa: E501
XML_END_JOB = b'<?xml version="1.0" encoding="utf-8" ?><cmd xmlns:ivec="http://www.canon.com/ns/cmd/2008/07/common/"><ivec:contents><ivec:operation>EndJob</ivec:operation><ivec:param_set servicetype="scan"><ivec:jobID>00000001</ivec:jobID></ivec:param_set></ivec:contents></cmd>'  # noqa: E501


class PrinterBusyError(RuntimeError):
    """The printer answered 0x1414 (busy) before the scan could start."""


@dataclass(frozen=True)
class ScanProgress:
    stage: str
    bytes_received: int = 0
    chunk: bytes = b""


ProgressCallback = Callable[[ScanProgress], None]


def log(msg):
    print(msg, flush=True)


def recv_until(sock, marker):
    data = bytearray()
    while marker not in data:
        chunk = sock.recv(1)
        if not chunk:
            raise EOFError("socket closed while reading headers")
        data.extend(chunk)
    return bytes(data)


def parse_headers(header_bytes):
    text = header_bytes.decode("iso-8859-1", "replace")
    lines = text.split("\r\n")
    status = lines[0]
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers


def read_chunked(sock):
    body = bytearray()
    while True:
        line = bytearray()
        while not line.endswith(b"\r\n"):
            b = sock.recv(1)
            if not b:
                raise EOFError("socket closed while reading chunk size")
            line.extend(b)
        size_text = line.strip().split(b";", 1)[0]
        if not size_text:
            continue
        size = int(size_text, 16)
        if size == 0:
            recv_until(sock, b"\r\n")
            break
        chunk = bytearray()
        while len(chunk) < size:
            part = sock.recv(size - len(chunk))
            if not part:
                raise EOFError("socket closed while reading chunk body")
            chunk.extend(part)
        body.extend(chunk)
        trailer = sock.recv(2)
        if trailer != b"\r\n":
            raise ValueError(f"bad chunk trailer: {trailer!r}")
    return bytes(body)


def read_response(sock):
    head = recv_until(sock, b"\r\n\r\n")
    status, headers = parse_headers(head)
    lower_status = status.lower()
    if "200" not in lower_status:
        body = b""
        if "content-length" in headers:
            n = int(headers.get("content-length", "0"))
            while len(body) < n:
                body += sock.recv(n - len(body))
        raise RuntimeError(f"HTTP failed: {status}; body={body[:300]!r}")

    if "chunked" in headers.get("transfer-encoding", "").lower():
        body = read_chunked(sock)
    else:
        n = int(headers.get("content-length", "0"))
        body = bytearray()
        while len(body) < n:
            part = sock.recv(n - len(body))
            if not part:
                raise EOFError("socket closed while reading body")
            body.extend(part)
        body = bytes(body)
    return status, headers, body


class Chmp:
    def __init__(self, host, timeout):
        self.host = host
        self.sock = socket.create_connection((host, 80), timeout=timeout)
        self.sock.settimeout(timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def close(self):
        with contextlib.suppress(OSError):
            self.sock.close()

    def post(self, body):
        req = (
            f"POST {EP} HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            "X-CHMP-Version: 1.4.0\r\n"
            "X-CHMP-Timeout: 20\r\n"
            "Content-Type: application/octet-stream\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: Keep-Alive\r\n"
            "\r\n"
        ).encode("ascii") + body
        self.sock.sendall(req)
        return read_response(self.sock)

    def get(self):
        req = (
            f"GET {EP} HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            "Content-Type: application/octet-stream\r\n"
            "Connection: Keep-Alive\r\n"
            "X-CHMP-Version: 1.4.0\r\n"
            "\r\n"
        ).encode("ascii")
        self.sock.sendall(req)
        return read_response(self.sock)

    def exchange(self, body, label):
        self.post(body)
        _status, _headers, resp = self.get()
        log(f"{label}: {len(resp)} bytes {resp[:24].hex() if resp else ''}")
        return resp


def checksum_params(params):
    if not params:
        return params
    params = bytearray(params)
    params[-1] = (-sum(params[:-1])) & 0xFF
    return bytes(params)


def build_command(code, params=b""):
    params = checksum_params(params)
    return struct.pack(">HH10xH", code, 0, len(params)) + params


def cmd_start_session():
    return bytes.fromhex("db200001000000000000000000000000")


def cmd_abort_session():
    return bytes.fromhex("ef200000000000000000000000000000")


def cmd_capability_query():
    return bytes.fromhex("f3200000000000000000000000000010")


def cmd_get_dimensions():
    return bytes.fromhex("dc200000000000000000000000000008")


def cmd_scan_start_3():
    return bytes.fromhex("d9200001000000000000000000000000")


def cmd_status_3():
    return bytes.fromhex("da200000000000000000000000000008")


def cmd_read_image(block_size_64k=READ_IMAGE_BLOCK_SIZE_64K):
    buf = bytearray(16)
    buf[0:2] = b"\xd4\x20"
    buf[12:14] = struct.pack(">H", block_size_64k)
    return bytes(buf)


def a4_params(dpi, grayscale=False):
    width = int(210.0 / 25.4 * dpi)
    height = int(297.0 / 25.4 * dpi)
    width = (width + 31) & ~31

    data = bytearray(0x38)
    data[0x00] = 0x01
    data[0x01] = 0x01
    data[0x02] = 0x01
    data[0x08:0x0A] = struct.pack(">H", dpi | 0x8000)
    data[0x0A:0x0C] = struct.pack(">H", dpi | 0x8000)
    data[0x0C:0x10] = struct.pack(">I", 0)
    data[0x10:0x14] = struct.pack(">I", 0)
    data[0x14:0x18] = struct.pack(">I", width)
    data[0x18:0x1C] = struct.pack(">I", height)
    if grayscale:
        data[0x1C] = 0x04
        data[0x1D] = 8
    else:
        data[0x1C] = 0x08
        data[0x1D] = 24
    data[0x1F] = 0x01
    data[0x20] = 0xFF
    data[0x21] = 0x82
    data[0x23] = 0x02
    data[0x24] = 0x01
    data[0x30] = 0x01
    return build_command(0xD820, bytes(data))


def status_code(resp):
    if len(resp) < 2:
        return None
    return struct.unpack(">H", resp[:2])[0]


def require_ok(resp, label):
    code = status_code(resp)

    if code == STATUS_BUSY:
        raise PrinterBusyError(f"{label}: printer is busy (0x1414)")

    if code != STATUS_OK:
        raise RuntimeError(f"{label} failed: code={code!r}, resp={resp.hex()}")


def parse_image_block(resp):
    require_ok(resp, "ReadImage")

    if len(resp) < IMAGE_BLOCK_HEADER_SIZE:
        raise RuntimeError(f"short image response: {resp.hex()}")

    end = (resp[8] & END_OF_SCAN_FLAG) != 0
    data_len = struct.unpack(">I", resp[12:16])[0]
    data = resp[IMAGE_BLOCK_HEADER_SIZE : IMAGE_BLOCK_HEADER_SIZE + data_len]

    if len(data) < data_len:
        raise RuntimeError(f"truncated image block: declared {data_len} bytes, received {len(data)}")

    return end, data_len, data


def require_xml_ok(resp, label):
    if b"OK" not in resp:
        raise RuntimeError(f"{label} rejected: {resp[:500]!r}")


def start_scan_session(conn, dpi, grayscale):
    """Run protocol steps 1-9: handshake, job/session setup, parameters, ScanStart3."""
    conn.exchange(b"\x00", "handshake 1")
    conn.exchange(b"\x00", "handshake 2")
    require_xml_ok(conn.exchange(XML_MODE_SHIFT_BLANK, "ModeShift blank"), "ModeShift blank")
    conn.exchange(cmd_capability_query(), "Capability pre")
    require_xml_ok(conn.exchange(XML_START_JOB, "StartJob"), "StartJob")
    require_xml_ok(conn.exchange(XML_MODE_SHIFT, "ModeShift job"), "ModeShift job")
    require_ok(conn.exchange(cmd_start_session(), "StartSession"), "StartSession")
    conn.exchange(cmd_capability_query(), "Capability session")
    require_ok(conn.exchange(a4_params(dpi, grayscale), "ScanParam3"), "ScanParam3")
    require_ok(conn.exchange(cmd_scan_start_3(), "ScanStart3"), "ScanStart3")


def poll_scan_state(conn):
    """Return the Status3 state byte, or None when the printer answers busy."""
    resp = conn.exchange(cmd_status_3(), "Status3")

    if status_code(resp) == STATUS_BUSY:
        log("  printer busy, retrying")
        return None

    require_ok(resp, "Status3")
    state = resp[STATUS3_STATE_OFFSET] if len(resp) > STATUS3_STATE_OFFSET else None
    log(f"  status byte[8]={state!r}")

    if state != SCAN_STATE_READY and state not in STAGE_BY_SCAN_STATE:
        raise RuntimeError(f"unexpected scan status byte: {state!r}, resp={resp.hex()}")

    return state


def wait_until_ready(conn, report):
    """Poll Status3 until scan data is ready, retrying while the printer is busy."""
    deadline = time.monotonic() + SCAN_READY_TIMEOUT_SECONDS

    while True:
        time.sleep(STATUS_POLL_INTERVAL_SECONDS)
        state = poll_scan_state(conn)

        if state == SCAN_STATE_READY:
            return

        if state is not None:
            report(ScanProgress(STAGE_BY_SCAN_STATE[state]))

        if time.monotonic() > deadline:
            raise TimeoutError(f"timed out after {SCAN_READY_TIMEOUT_SECONDS}s waiting for scan data")


def read_image(conn, report):
    """Collect ReadImage blocks until the printer flags end-of-scan.

    Fails if no data arrives for READ_IMAGE_IDLE_TIMEOUT_SECONDS or the whole
    transfer exceeds READ_IMAGE_TOTAL_TIMEOUT_SECONDS.
    """
    image = bytearray()
    started_at = time.monotonic()
    last_data_at = started_at

    for block_index in itertools.count():
        resp = conn.exchange(cmd_read_image(), f"ReadImage {block_index:04d}")
        end, declared_len, data = parse_image_block(resp)
        image.extend(data)
        log(f"  chunk declared={declared_len} used={len(data)} total={len(image)} end={end}")

        if data:
            report(ScanProgress(STAGE_RECEIVING, len(image), chunk=data))

        if end:
            return bytes(image)

        now = time.monotonic()

        if data:
            last_data_at = now

        if now - last_data_at > READ_IMAGE_IDLE_TIMEOUT_SECONDS:
            raise TimeoutError(f"no image data for {READ_IMAGE_IDLE_TIMEOUT_SECONDS}s after {len(image)} bytes")

        if now - started_at > READ_IMAGE_TOTAL_TIMEOUT_SECONDS:
            raise TimeoutError(f"image transfer exceeded {READ_IMAGE_TOTAL_TIMEOUT_SECONDS}s after {len(image)} bytes")


def end_scan_session(conn):
    """Best-effort cleanup so the printer never stays stuck in scan mode."""
    try:
        conn.exchange(cmd_abort_session(), "AbortSession")
        conn.exchange(XML_END_JOB, "EndJob")
        conn.exchange(b"\x00", "cleanup handshake")
    except Exception as exc:  # cleanup must not mask the scan error
        log(f"cleanup warning: {exc}")


def ignore_progress(_progress):
    return None


def scan(
    host,
    *,
    dpi=DEFAULT_DPI,
    grayscale=False,
    timeout=DEFAULT_TIMEOUT_SECONDS,
    on_progress: ProgressCallback | None = None,
):
    """Scan one A4 page and return the JPEG bytes.

    Raises PrinterBusyError when the printer is busy before the scan starts,
    TimeoutError when it stops responding, and RuntimeError on protocol errors.
    """
    report = on_progress or ignore_progress
    report(ScanProgress(STAGE_CONNECTING))
    conn = Chmp(host, timeout)

    try:
        start_scan_session(conn, dpi, grayscale)
        report(ScanProgress(STAGE_PREPARING))
        wait_until_ready(conn, report)
        conn.exchange(cmd_get_dimensions(), "GetDimensions")
        image = read_image(conn, report)
    finally:
        end_scan_session(conn)
        conn.close()

    if not image.startswith(JPEG_START_OF_IMAGE):
        raise RuntimeError(f"scan data is not a JPEG: starts with {image[:16].hex()}")

    return image


def parse_args(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", required=True, help="printer IP address or hostname")
    parser.add_argument("--dpi", type=int, default=150)
    parser.add_argument("--gray", action="store_true")
    parser.add_argument("--out", default="scan.jpg")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    image = scan(args.host, dpi=args.dpi, grayscale=args.gray, timeout=args.timeout)

    with open(args.out, "wb") as f:
        f.write(image)

    log(f"saved {len(image)} bytes to {args.out}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        raise
