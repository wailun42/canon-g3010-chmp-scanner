import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SCANS_DIR = "./scans"
DEFAULT_PORT = 8000
STATE_FILE_NAME = "chmp-printer.json"


@dataclass(frozen=True)
class Settings:
    printer_host: str | None
    scans_dir: Path
    port: int
    state_file: Path

    @classmethod
    def from_env(cls, environ: Mapping[str, str] = os.environ) -> "Settings":
        scans_dir = Path(environ.get("CHMP_SCANS_DIR", DEFAULT_SCANS_DIR))
        default_state_file = scans_dir.resolve().parent / STATE_FILE_NAME

        return cls(
            printer_host=environ.get("CHMP_PRINTER_HOST") or None,
            scans_dir=scans_dir,
            port=int(environ.get("CHMP_PORT", DEFAULT_PORT)),
            state_file=Path(environ.get("CHMP_STATE_FILE", default_state_file)),
        )
