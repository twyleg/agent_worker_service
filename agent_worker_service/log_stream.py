"""Bounded redacted log reads with authenticated, replacement-aware cursors."""
from __future__ import annotations

import hashlib
import hmac
import os
import threading
from pathlib import Path
from typing import BinaryIO

from agent_worker_service.redaction import Redactor

LIMIT = 65536
MAX_LINE = 1024 * 1024
# Writers hold this only while writing/flushing a local batch. Readers capture
# the committed size under the lock, then perform disk and HTTP work separately.
LOG_WRITE_LOCK = threading.Lock()


def anchor(stream: BinaryIO, offset: int) -> str:
    stream.seek(max(0, offset - 128))
    return hashlib.sha256(stream.read(min(offset, 128))).hexdigest()


def signature(key: bytes, path: Path, cursor: str) -> str:
    return hmac.digest(key, f"{path}:{cursor}".encode(), "sha256").hex()


def position(stream: BinaryIO, path: Path, cursor: str, key: bytes, identity: str, size: int) -> int | None:
    try:
        device, inode, offset, digest, mac = cursor.split(":")
        payload = ":".join((device, inode, offset, digest))
        if not hmac.compare_digest(signature(key, path, payload).encode(), mac.encode()):
            return None
        value = int(offset)
        if f"{device}:{inode}" == identity and 0 <= value <= size and anchor(stream, value) == digest:
            return value
    except (ValueError, OverflowError):
        pass
    return None


def read_log(path: Path, redactor: Redactor, key: bytes, cursor: str = "") -> dict:
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return {"log": "", "cursor": "", "reset": bool(cursor), "more": False}
    with stream:
        with LOG_WRITE_LOCK:
            stat = os.fstat(stream.fileno())
        identity = f"{stat.st_dev}:{stat.st_ino}"
        offset = position(stream, path, cursor, key, identity, stat.st_size)
        reset = offset is None
        if reset:
            offset = max(0, stat.st_size - LIMIT)
            if offset:
                # Never begin redaction in the middle of a historical line.
                stream.seek(offset - 1)
                if stream.read(1) != b"\n":
                    stream.readline(stat.st_size - offset)
                offset = stream.tell()
        stream.seek(offset)
        end = min(offset + LIMIT, stat.st_size)
        lines = []
        characters = 0
        while stream.tell() < end:
            line_start = stream.tell()
            line = stream.readline(min(MAX_LINE + 1, stat.st_size - line_start))
            if not line:
                break
            if len(line) > MAX_LINE:
                if lines:
                    stream.seek(line_start)
                    break
                # A pathological line cannot be safely split before redaction.
                # Consume it using bounded reads.
                while not line.endswith(b"\n") and stream.tell() < stat.st_size:
                    line = stream.readline(min(LIMIT, stat.st_size - stream.tell()))
                    if not line:
                        break
                lines.append("[Oversized log line omitted]\n")
                break
            if stream.tell() > end and line_start != offset:
                stream.seek(line_start)
                break
            text = redactor.text(line.decode("utf-8", errors="replace"))
            if characters + len(text) > LIMIT and lines:
                stream.seek(line_start)
                break
            if len(text) > MAX_LINE:
                text = "[Oversized log line omitted]\n"
            lines.append(text)
            characters += len(text)
        next_offset = stream.tell()
        payload = f"{identity}:{next_offset}:{anchor(stream, next_offset)}"
        return {"log": "".join(lines), "cursor": f"{payload}:{signature(key, path, payload)}",
                "reset": reset, "more": next_offset < stat.st_size}
