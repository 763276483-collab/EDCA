"""A random installation label for distinguishing authorized mirror hosts.

This is neither a grant nor a credential. A backup of a database on another
computer must not turn the new installation into the old synchronization peer.
"""
import os
import re
import secrets
from pathlib import Path


def installation_id(root) -> str:
    directory = Path(root) / "device-link"
    path = directory / "mirror_host_id"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if not path.is_file():
            candidate = secrets.token_hex(16)
            try:
                with path.open("x", encoding="ascii") as stream:
                    stream.write(candidate + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            except FileExistsError:
                pass
        if path.stat().st_size > 40:
            return ""
        saved = path.read_text(encoding="ascii").strip()
        return saved if re.fullmatch(r"[0-9a-f]{32}", saved) else ""
    except (OSError, UnicodeError):
        # Do not silently mint a different identity or fall back to an IP.
        return ""
