"""In-process fake of a Canon CHMP printer, speaking the HTTP framing the real one uses."""

import socket
import struct
import threading
from dataclasses import dataclass

SAMPLE_JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 40 + b"\xff\xd9"

ACK = b"\x06\x06"
BUSY = b"\x14\x14"
NAK = b"\x15\x15"

HANDSHAKE_BODY = b"\x00"
XML_PREFIX = b"<?xml"
XML_OK_RESPONSE = b'<?xml version="1.0"?><cmd><response>OK</response></cmd>'

OPCODE_SIZE = 2
OPCODE_START_SESSION = b"\xdb\x20"
OPCODE_CAPABILITY = b"\xf3\x20"
OPCODE_SCAN_PARAM = b"\xd8\x20"
OPCODE_SCAN_START = b"\xd9\x20"
OPCODE_STATUS = b"\xda\x20"
OPCODE_DIMENSIONS = b"\xdc\x20"
OPCODE_READ_IMAGE = b"\xd4\x20"
OPCODE_ABORT_SESSION = b"\xef\x20"

COMMAND_NAME_HANDSHAKE = "handshake"
COMMAND_NAME_XML = "xml"
COMMAND_NAME_BY_OPCODE = {
    OPCODE_START_SESSION: "start_session",
    OPCODE_CAPABILITY: "capability",
    OPCODE_SCAN_PARAM: "scan_param",
    OPCODE_SCAN_START: "scan_start",
    OPCODE_STATUS: "status",
    OPCODE_DIMENSIONS: "dimensions",
    OPCODE_READ_IMAGE: "read_image",
    OPCODE_ABORT_SESSION: "abort_session",
}

GENERIC_ACK_RESPONSE = ACK + bytes(14)
STATUS_PADDING_SIZE = 6
SCAN_STATE_SCANNING = 0x02
SCAN_STATE_READY = 0x03

IMAGE_BLOCK_HEADER_SIZE = 16
END_OF_SCAN_FLAG = 0x20
END_FLAG_OFFSET = 8
DATA_LENGTH_OFFSET = 12
TRUNCATED_BLOCK_KEPT_BYTES = 100

DEFAULT_IMAGE_CHUNKS = (SAMPLE_JPEG[:3000], SAMPLE_JPEG[3000:7000], SAMPLE_JPEG[7000:])

LOCALHOST = "127.0.0.1"
HTTP_OK_LINE = b"HTTP/1.1 200 OK\r\n"
CRLF = b"\r\n"


@dataclass(frozen=True)
class PrinterBehavior:
    """How the fake printer should act during one scan."""

    image_chunks: tuple[bytes, ...] = DEFAULT_IMAGE_CHUNKS
    chunked_transfer: bool = False
    busy_status_polls: int = 0
    scanning_status_polls: int = 2
    busy_on_start_session: bool = False
    reject_scan_params: bool = False
    truncated_block_index: int | None = None


def build_image_block(data, *, end, declared_length=None):
    header = bytearray(IMAGE_BLOCK_HEADER_SIZE)
    header[0:OPCODE_SIZE] = ACK
    header[END_FLAG_OFFSET] = END_OF_SCAN_FLAG if end else 0
    header[DATA_LENGTH_OFFSET:IMAGE_BLOCK_HEADER_SIZE] = struct.pack(
        ">I", len(data) if declared_length is None else declared_length
    )

    return bytes(header) + data


def classify_command(body):
    """Return a short readable name for a request body (e.g. 'abort_session')."""
    if body == HANDSHAKE_BODY:
        return COMMAND_NAME_HANDSHAKE

    if body.startswith(XML_PREFIX):
        return COMMAND_NAME_XML

    return COMMAND_NAME_BY_OPCODE.get(body[:OPCODE_SIZE], body[:OPCODE_SIZE].hex())


def encode_http_response(payload, *, chunked):
    if not chunked:
        return HTTP_OK_LINE + b"Content-Length: %d\r\n\r\n" % len(payload) + payload

    middle = len(payload) // 2
    parts = [part for part in (payload[:middle], payload[middle:]) if part]
    body = b"".join(b"%x\r\n%s\r\n" % (len(part), part) for part in parts) + b"0\r\n\r\n"

    return HTTP_OK_LINE + b"Transfer-Encoding: chunked\r\n\r\n" + body


class FakePrinter:
    """Accepts one connection on an ephemeral port and answers CHMP POST/GET pairs.

    Each POST stores the reply for the GET that follows, mirroring the real printer.
    """

    def __init__(self, behavior=PrinterBehavior()):
        self.behavior = behavior
        self.commands = []
        self.requests = []
        self.status_poll_count = 0
        self._next_block_index = 0
        self._handlers = {
            OPCODE_START_SESSION: self._reply_start_session,
            OPCODE_SCAN_PARAM: self._reply_scan_param,
            OPCODE_STATUS: self._reply_status,
            OPCODE_READ_IMAGE: self._reply_read_image,
        }
        self._server_socket = socket.socket()
        self._server_socket.bind((LOCALHOST, 0))
        self._server_socket.listen(1)
        self.port = self._server_socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def command_names(self):
        return [classify_command(body) for body in self.commands]

    def commands_named(self, name):
        return [body for body in self.commands if classify_command(body) == name]

    def close(self):
        self._server_socket.close()

    def _reply_for(self, body):
        if body == HANDSHAKE_BODY:
            return HANDSHAKE_BODY

        if body.startswith(XML_PREFIX):
            return XML_OK_RESPONSE

        handler = self._handlers.get(body[:OPCODE_SIZE])

        return handler() if handler else GENERIC_ACK_RESPONSE

    def _reply_start_session(self):
        if self.behavior.busy_on_start_session:
            return BUSY + bytes(STATUS_PADDING_SIZE)

        return GENERIC_ACK_RESPONSE

    def _reply_scan_param(self):
        if self.behavior.reject_scan_params:
            return NAK

        return GENERIC_ACK_RESPONSE

    def _reply_status(self):
        self.status_poll_count += 1
        polls_after_busy = self.status_poll_count - self.behavior.busy_status_polls

        if polls_after_busy <= 0:
            return BUSY + bytes(STATUS_PADDING_SIZE)

        is_scanning = polls_after_busy <= self.behavior.scanning_status_polls
        state = SCAN_STATE_SCANNING if is_scanning else SCAN_STATE_READY

        return ACK + bytes(STATUS_PADDING_SIZE) + bytes([state])

    def _reply_read_image(self):
        index = self._next_block_index
        self._next_block_index += 1
        chunks = self.behavior.image_chunks
        chunk = chunks[index]
        is_last = index == len(chunks) - 1

        if index == self.behavior.truncated_block_index:
            return build_image_block(chunk[:TRUNCATED_BLOCK_KEPT_BYTES], end=is_last, declared_length=len(chunk))

        return build_image_block(chunk, end=is_last)

    def _read_request(self, reader):
        request_line = reader.readline()

        if not request_line:
            return None

        headers = {}

        while True:
            header_line = reader.readline()

            if header_line in (CRLF, b""):
                break

            name, value = header_line.decode().split(":", 1)
            headers[name.strip().lower()] = value.strip()

        return request_line, headers

    def _serve(self):
        try:
            connection, _ = self._server_socket.accept()
            self._answer_requests(connection)
        except (OSError, IndexError):
            return

    def _answer_requests(self, connection):
        reader = connection.makefile("rb")
        pending_reply = b""
        chunked = self.behavior.chunked_transfer

        while True:
            request = self._read_request(reader)

            if request is None:
                return

            request_line, headers = request
            self.requests.append((request_line.decode().strip(), headers))

            if not request_line.startswith(b"POST"):
                connection.sendall(encode_http_response(pending_reply, chunked=chunked))
                continue

            body = reader.read(int(headers["content-length"]))
            self.commands.append(body)
            pending_reply = self._reply_for(body)
            connection.sendall(encode_http_response(b"", chunked=chunked))
