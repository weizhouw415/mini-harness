"""Keep the local macOS host awake for the lifetime of the server."""

import os
import subprocess
import sys
from pathlib import Path


class KeepAwake:
    executable = Path("/usr/bin/caffeinate")

    def __init__(self, data_dir: Path, *, local_ui: bool):
        self.preference = data_dir / "keep-awake"
        self.supported = local_ui and sys.platform == "darwin" and self.executable.is_file()
        self.process: subprocess.Popen | None = None

    @property
    def enabled(self) -> bool:
        return self.preference.is_file()

    @property
    def active(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self) -> None:
        if self.supported and not self.active:
            # Prevent idle system sleep while allowing the display to turn off.
            # Bind the assertion to the server PID even on an unclean shutdown.
            self.process = subprocess.Popen([
                str(self.executable), "-i", "-w", str(os.getpid()),
            ], stdin=subprocess.DEVNULL)

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            process.terminate()

    def save(self, enabled: bool) -> None:
        if enabled:
            was_active = self.active
            self.start()
            try:
                self.preference.touch(mode=0o600, exist_ok=True)
            except OSError:
                if not was_active:
                    self.stop()
                raise
        else:
            self.preference.unlink(missing_ok=True)
            self.stop()
