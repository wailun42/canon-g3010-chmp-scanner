# Canon G3010 CHMP Scanner — Reverse-Engineered Network Scan Protocol

A working Linux scan client for the Canon PIXMA G3010 (and likely related Canon G-series inkjets) that talks the printer's undocumented **CHMP** protocol directly over HTTP — no Windows box, no vendor scan utility, no SANE backend required.

## The problem

Canon ships a proper Linux driver path for **printing** (CUPS/IPP works fine), but not for **scanning** on a lot of its consumer inkjet MFPs, including the G-series. The only supported way to scan is the Canon PRINT mobile app or a Windows/Mac desktop utility — there's no SANE backend, and the printer doesn't speak any of the standard network scan protocols cleanly:

| Protocol tried | Result |
|---|---|
| eSCL (the modern "just works" standard, 20+ path variants) | All 404 — the mDNS-advertised `rp=` path couldn't be resolved across subnets |
| BJNP (Canon's older UDP discovery/scan protocol, port 8612) | No response |
| WSD (WS-Discovery/WS-Scan, UDP 3702 + HTTP) | No response / 404 |
| SNMP (port 161) | No response |
| Anything beyond ports 80 / 443 / 631 / 9100 | Closed |

That left one option: reverse-engineer whatever protocol the Canon PRINT app actually uses.

## The approach

27 probe scripts, incrementally testing hypotheses against the printer's HTTP endpoint (`/canon/ij/command2/port3`) — session setup, TLS behavior, command framing — before the breakthrough. None of those probes were wasted: each one eliminated a dead path and proved out part of the transport (the endpoint, the session handshake shape, that TLS 1.2 was required on port 443, etc.).

The actual breakthrough came from [`pixma-rs`](https://github.com/pdrgds/pixma-rs), a project that had reverse-engineered a related Canon printer's protocol from Canon PRINT app packet captures. Comparing that against what had been tried revealed the exact protocol version mismatch:

| What was being tried | What the app actually does |
|---|---|
| `X-CHMP-Version: 1.1.0` | `X-CHMP-Version: 1.4.0` |
| ModeShift *after* StartJob | Blank-job ModeShift **before** StartJob |
| No capability query | `0xf320` capability query before **and** after StartSession |
| StartSession flags = `0x0000` | StartSession flags = `0x0001` |
| ReadImage with params + checksum | ReadImage with block size at header bytes 12-13, **no** params/checksum |
| Status3 always returning `0x1515` | Status3 works — request 8 response bytes via header bytes 14-15 |

`0x1515` had looked like a permanent NAK for `ReadImage`/`Status3` — it was actually just the wrong protocol version reporting "not implemented."

## The protocol: Canon CHMP 1.4.0 over HTTP

**Endpoint:** `POST /canon/ij/command2/port3` immediately followed by `GET /canon/ij/command2/port3` (a request/response pair per command — the POST carries the command, the GET retrieves the response).

**Scan sequence:**

```
1.  Ping handshake (0x00 byte)                     ×2
2.  Blank-job ModeShift (XML)                      — BEFORE StartJob
3.  Capability query (0xf320)
4.  StartJob (XML)
5.  ModeShift, mode=1 (XML)
6.  StartSession (0xdb20, flags=0x0001)             → expect 0x0606
7.  Capability query (0xf320)                       — again, after StartSession
8.  ScanParam3 (0xd820, params + checksum)          → expect 0x0606
9.  ScanStart3 (0xd920, flags=0x0001)                — triggers the physical scan
10. Status3 (0xda20) polling loop                    until status byte == ready
11. GetDimensions (0xdc20)
12. ReadImage (0xd420) loop                          — block size in header bytes 12-13, no params/checksum
13. AbortSession (0xef20) + EndJob (XML) + cleanup handshake
```

**Command codes:**

```
CMD_CAPABILITY    = 0xf320
CMD_START_SESSION = 0xdb20
CMD_SCAN_PARAM3   = 0xd820
CMD_SCAN_START3   = 0xd920
CMD_STATUS3       = 0xda20   # needs rlen=8 in the request header to get a real answer
CMD_READ_IMAGE    = 0xd420   # block size at header bytes 12-13, no checksum
CMD_ABORT_SESSION = 0xef20
CMD_GET_DIMENSIONS= 0xdc20
```

**Response status codes:**

- `0x0606` — ACK / OK
- `0x1515` — NAK (returned permanently by `ReadImage`/`Status3` under the wrong protocol version)
- `0x1414` — busy

**Notes on HTTPS (port 443):** same CHMP semantics, but requires forcing `TLSv1.2` as the *maximum* version — the printer's embedded server doesn't speak 1.3, and the self-signed cert is only valid for the printer's LAN IP.

## Repo layout

```
src/
  chmp_scan.py    single-file client, read top to bottom for the full protocol implementation
  chmp_web/       FastAPI web UI on top of chmp_scan.scan() (see "Web UI" below)
tests/            pytest suite; fake_printer.py emulates the CHMP endpoint
```

Inside `chmp_scan.py`:

| Section | What it does |
|---|---|
| `log`, `recv_until`, `parse_headers`, `read_chunked`, `read_response` | Raw HTTP + chunked-transfer parsing over a bare socket — no `requests`/`urllib`, since CHMP needs manual control of the POST-then-GET framing |
| `class Chmp` | Session wrapper: opens the socket/TLS connection, drives each command as a POST-then-GET pair |
| `build_command`, `checksum_params` | Binary command framing — header bytes, param payload, checksum |
| `cmd_start_session`, `cmd_abort_session`, `cmd_capability_query`, `cmd_get_dimensions`, `cmd_scan_start_3`, `cmd_status_3`, `cmd_read_image` | One builder per CHMP command code (see command table above) |
| `a4_params` | Builds the ScanParam3 payload for a given DPI / color mode |
| `status_code`, `require_ok`, `parse_image_block` | Response decoding — status bytes, ACK/NAK/busy checks, JPEG block extraction from `ReadImage` (a block shorter than its declared length is an error) |
| `start_scan_session`, `wait_until_ready`, `read_image`, `end_scan_session` | The 13-step sequence split in phases; `wait_until_ready` retries while Status3 answers busy, `read_image` is bounded by idle/total time (600 dpi streams ~530 blocks) |
| `scan` | Library entrypoint — returns the JPEG bytes and reports `ScanProgress` (connecting → preparing → scanning → receiving); raises `PrinterBusyError` if the printer is busy before the scan starts |
| `main` | CLI entrypoint — arg parsing, calls `scan()`, writes the output file |

## Usage

```bash
python src/chmp_scan.py --host <printer-ip> --dpi 300 --out scan.jpg
python src/chmp_scan.py --host <printer-ip> --dpi 600 --gray --out scan-gray.jpg
```

Requires the printer to already be reachable on the network (same LAN, or routed via VPN/Tailscale). No SANE, no drivers, no vendor app. The CLI itself needs only the Python standard library.

## Web UI

A small web page to scan from any device on the home network (phone included): pick 150 / 300 / 600 dpi and color or gray, watch the progress live, preview and download the JPEG. Every scan is also kept in a history folder, so nothing is lost if a download fails. Only one scan runs at a time; while it runs the button is disabled on every open page.

<p>
  <img src="docs/screenshot-mobile.png" alt="Scan page on a phone: the finished scan as a numbered frame circled in red, with Compartilhar and Baixar below and the quality and color choices at the bottom" width="260">
  <img src="docs/screenshot-desktop.png" alt="Scan page on a desktop: the finished scan on the left, actions, scan controls and the numbered history strip on the right" width="560">
</p>

*Screenshots use a synthetic document and simulated scans.*

```bash
uv sync
uv run web                 # http://<this-machine-ip>:8000
```

The printer is found automatically: the server listens for Canon printers advertising themselves on the local network (mDNS/DNS-SD, through the pure-Python `zeroconf` library, so nothing to install on the system). With exactly one Canon printer on the network it is used and remembered; with several, pick one from the printer button at the top of the page. The choice is stored by the printer's stable identity, not its IP, so a DHCP lease change does not break anything. If discovery cannot see the printer (other subnet, VPN), use "Adicionar por IP" on the page, or pin it with `CHMP_PRINTER_HOST`.

| Variable | Default | |
|---|---|---|
| `CHMP_PRINTER_HOST` | _(none)_ | optional: pin the printer by IP or hostname; the page then cannot switch printers |
| `CHMP_SCANS_DIR` | `./scans` | history folder |
| `CHMP_STATE_FILE` | `<parent of CHMP_SCANS_DIR>/chmp-printer.json` | where the chosen printer is remembered |
| `CHMP_PORT` | `8000` | HTTP port (binds `0.0.0.0`) |

On macOS, if scans fail with `No route to host` even though the printer is reachable, allow Python under System Settings → Privacy & Security → Local Network.

There is no authentication: run it only on a trusted LAN.

## Development

```bash
uv sync
uv run ruff check src tests && uv run ruff format --check src tests
uv run pytest
```

## Where this ended up deployed

In production this is wired into a Discord bot (`/printer scan`, `/printer print`, `/printer status`) as an agent skill, alongside CUPS-based printing — so print/scan works over chat without touching the printer's own (Canon-app-only) UI.

## Potential / future work

The CHMP protocol family is very likely shared across other Canon G-series consumer inkjets (G1010/G2010/G4010/etc.), which have the exact same "no Linux scan path" problem. This repo currently documents and solves it for the G3010 specifically; generalizing `chmp_scan.py` into a small SANE-backend-style tool that autodetects capability differences across models would turn this from "one printer's fix" into something the broader Canon-on-Linux community could actually use — that's the natural next step if there's interest.

## Credit

Built on protocol groundwork from [`pixma-rs`](https://github.com/pdrgds/pixma-rs).
