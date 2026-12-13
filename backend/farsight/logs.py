"""Tails the server log files into the logs table (handles truncation on restart and rotation).

The worldserver writes Server.log in "w" mode (truncated at each start) and DBErrors.log/Auth.log in
append mode, without timestamps or levels; lines get the time they were read and a level from a
simple heuristic. On first sight of a file Farsight starts at its end (no backfill of old history).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re

from .store import Store, now_ms

log = logging.getLogger("farsight.logs")

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
ERR = re.compile(r"\b(error|crash|assert(ion)?|exception|fatal|segmentation)\b", re.I)
WARN = re.compile(r"\b(warn(ing)?|deprecated)\b", re.I)
CHUNK = 4 * 2**20
HEAD = 256


def classify(source: str, line: str) -> str:
    if source == "DBErrors":
        return "db_error"
    if ERR.search(line):
        return "error"
    if WARN.search(line):
        return "warning"
    return "info"


class LogFile:
    def __init__(self, realm: str, source: str, path: str, store: Store):
        self.realm, self.source, self.path, self.store = realm, source, path, store
        self.key = f"logs.{realm}.{source}"
        st = store.get_meta(self.key, None)
        self.offset: int | None = st["offset"] if st else None
        self.inode: int | None = st["inode"] if st else None
        self.head: str | None = st["head"] if st else None
        self.partial = b""

    def _head_hash(self, f) -> str:
        f.seek(0)
        return hashlib.sha1(f.read(HEAD)).hexdigest()

    def read_new(self) -> list[str]:
        """Blocking; returns complete new lines."""
        try:
            fd = open(self.path, "rb")
        except FileNotFoundError:
            return []
        with fd as f:
            st = os.fstat(f.fileno())
            head = self._head_hash(f) if st.st_size >= HEAD else None
            if self.offset is None:  # first time: start at the end
                self.offset, self.inode, self.head = st.st_size, st.st_ino, head
                return []
            reset = (st.st_ino != self.inode or st.st_size < self.offset
                     or (head is not None and self.head is not None and head != self.head))
            if reset:
                self.offset, self.partial = 0, b""
            self.inode = st.st_ino
            if head is not None:
                self.head = head
            if st.st_size == self.offset:
                return []
            f.seek(self.offset)
            data = f.read(CHUNK)
            self.offset += len(data)
        data = self.partial + data
        lines = data.split(b"\n")
        self.partial = lines.pop()
        if len(self.partial) > 65536:  # runaway line without newline
            lines.append(self.partial)
            self.partial = b""
        return [ANSI.sub("", ln.decode("utf-8", "replace")).rstrip("\r") for ln in lines]

    def save(self) -> None:
        self.store.set_meta(self.key, {"offset": self.offset - len(self.partial) if self.offset else self.offset,
                                       "inode": self.inode, "head": self.head})


class LogTailer:
    def __init__(self, store: Store, files: list[tuple[str, str, str]]):
        self.store = store
        self.files = [LogFile(r, s, p, store) for r, s, p in files]

    async def run(self) -> None:
        while True:
            for lf in self.files:
                try:
                    lines = await asyncio.to_thread(lf.read_new)
                except Exception as e:  # noqa: BLE001
                    log.warning("reading %s: %s", lf.path, e)
                    continue
                if lines:
                    t = now_ms()
                    rows = [(lf.realm, lf.source, t, classify(lf.source, ln), ln) for ln in lines if ln.strip()]
                    for i in range(0, len(rows), 2000):
                        self.store.add_logs(rows[i:i + 2000])
                        await asyncio.sleep(0)
                lf.save()
            await asyncio.sleep(1.0)
