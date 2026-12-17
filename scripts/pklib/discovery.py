"""Inbox discovery with a file-stability check (spec 03 §3).

A file is stable only if its size and mtime survive a short wait, so a file
still being copied into the inbox is skipped for the next run rather than
ingested half-written.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

IGNORED_SUFFIXES = {
    ".swp",
    ".swo",
    ".part",
    ".crdownload",
    ".download",
    ".tmp",
}


@dataclass
class Candidate:
    path: Path
    name: str
    size: int
    mtime_ns: int
    stable: bool = True
    reason: str = ""  # "" | "unstable"


@dataclass
class DiscoveryResult:
    candidates: list[Candidate] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)  # skipped/ignored notes

    @property
    def unstable(self) -> list[Candidate]:
        return [c for c in self.candidates if not c.stable]

    @property
    def ready(self) -> list[Candidate]:
        return [c for c in self.candidates if c.stable]


def _is_ignored(name: str) -> bool:
    if name.startswith("."):
        return True
    if name.endswith("~"):
        return True
    dot = name.rfind(".")
    if dot == -1:
        return False
    return name[dot:].lower() in IGNORED_SUFFIXES


def discover(
    inbox: Path,
    stable_seconds: float,
    sleep: Callable[[float], None] = time.sleep,
) -> DiscoveryResult:
    result = DiscoveryResult()
    inbox = Path(inbox)
    if not inbox.is_dir():
        return result
    for entry in sorted(inbox.iterdir()):
        if _is_ignored(entry.name):
            result.events.append({"event": "skipped_ignored", "name": entry.name})
            continue
        if entry.is_dir():
            result.events.append({"event": "skipped_dir", "name": entry.name})
            continue
        stat1 = entry.stat()
        if stable_seconds > 0:
            sleep(stable_seconds)
        stat2 = entry.stat()
        if stat1.st_size != stat2.st_size or stat1.st_mtime_ns != stat2.st_mtime_ns:
            result.candidates.append(
                Candidate(
                    path=entry,
                    name=entry.name,
                    size=stat2.st_size,
                    mtime_ns=stat2.st_mtime_ns,
                    stable=False,
                    reason="unstable",
                )
            )
        else:
            result.candidates.append(
                Candidate(
                    path=entry,
                    name=entry.name,
                    size=stat2.st_size,
                    mtime_ns=stat2.st_mtime_ns,
                )
            )
    return result
