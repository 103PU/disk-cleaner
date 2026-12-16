r"""Smart Duplicate File Finder (v2.5.0 / SPEC 6.2 extension).

Uses a 3-phase minimal-I/O algorithm:
1. Exact file size matching (discards unique file sizes with zero extra I/O).
2. 4 KB header SHA-256 fingerprinting (discards different headers with 1 block read).
3. Full streaming SHA-256 validation only for hash-colliding candidates.
"""

from __future__ import annotations

import hashlib
import os
import stat
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Final

from . import platform_win as win
from .fsutil import fast_iter_files, is_reparse
from .jobs import CancelToken

HEADER_CHUNK_SIZE: Final = 4096
HASH_CHUNK_SIZE: Final = 262_144


def _node_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass(frozen=True)
class DuplicateItem:
    """One file in a duplicate cluster."""

    name: str
    path: str
    size: int
    mtime: float
    suggested_keep: bool
    node_id: str = field(default_factory=_node_id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "name": self.name,
            "path": self.path,
            "size": self.size,
            "mtime": self.mtime,
            "suggested_keep": self.suggested_keep,
        }


@dataclass
class DuplicateGroup:
    """A cluster of identical files sharing the exact same SHA-256 checksum."""

    group_id: str
    size: int
    wasted_size: int
    hash: str
    items: list[DuplicateItem] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "size": self.size,
            "wasted_size": self.wasted_size,
            "hash": self.hash,
            "items": [item.as_dict() for item in self.items],
        }


@dataclass
class DuplicatesResult:
    """Summary result of a duplicate scan."""

    root: str
    groups: list[DuplicateGroup] = field(default_factory=list)
    scanned_files: int = 0
    scanned_dirs: int = 0
    total_wasted: int = 0
    truncated: bool = False
    elapsed_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "groups": [g.as_dict() for g in self.groups],
            "scanned_files": self.scanned_files,
            "scanned_dirs": self.scanned_dirs,
            "total_wasted": self.total_wasted,
            "truncated": self.truncated,
            "elapsed_s": self.elapsed_s,
        }


def _open_path(path: str) -> str:
    if win.IS_WINDOWS and len(path) >= 248:
        return win.long_path(path)
    return path


def _read_header_hash(path: str, size: int) -> bytes:
    """Hash first 4 KB (plus last 4 KB for files > 8 KB) to reject mismatches in O(1)."""
    with open(_open_path(path), "rb") as f:
        head = f.read(HEADER_CHUNK_SIZE)
        if size > HEADER_CHUNK_SIZE * 2:
            f.seek(size - HEADER_CHUNK_SIZE)
            tail = f.read(HEADER_CHUNK_SIZE)
            h = hashlib.sha256(head)
            h.update(tail)
            return h.digest()
        return hashlib.sha256(head).digest()


def _compute_full_hash(
    path: str, token: CancelToken | None = None, deadline: float | None = None
) -> str:
    h = hashlib.sha256()
    with open(_open_path(path), "rb") as f:
        while chunk := f.read(HASH_CHUNK_SIZE):
            if token is not None and token.stopped:
                return ""
            if deadline is not None and time.monotonic() >= deadline:
                return ""
            h.update(chunk)
    return h.hexdigest()


def find_duplicates(
    root: str,
    *,
    min_size_bytes: int = 1024,
    limit_groups: int = 100,
    token: CancelToken | None = None,
    budget_s: float | None = None,
    progress_fn: Callable[[int, int, str], None] | None = None,
) -> DuplicatesResult:
    """Scan root using 3-phase parallel Win32 + SHA-256 duplicate detection."""
    t0 = time.monotonic()
    deadline = None if budget_s is None else t0 + budget_s
    abs_root = os.path.abspath(root)
    result = DuplicatesResult(root=abs_root)

    if token is not None and token.stopped:
        result.truncated = True
        result.elapsed_s = time.monotonic() - t0
        return result

    # Phase 1: Size grouping (Win32 fast traversal + top-level fan-out)
    # size -> list of (path, name, mtime)
    by_size: dict[int, list[tuple[str, str, float]]] = defaultdict(list)
    subdirs: list[str] = []
    progress_lock = threading.Lock()
    shared_dirs = 1
    shared_files = 0
    result.scanned_dirs += 1
    try:
        with os.scandir(abs_root) as it:
            for entry in it:
                if token is not None and token.stopped:
                    result.truncated = True
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    result.truncated = True
                    break
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                attrs = getattr(st, "st_file_attributes", 0)
                if is_reparse(entry, attrs):
                    continue
                mode = st.st_mode
                if stat.S_ISDIR(mode):
                    subdirs.append(entry.path)
                elif stat.S_ISREG(mode):
                    result.scanned_files += 1
                    shared_files += 1
                    size = st.st_size
                    if size >= min_size_bytes and size > 0:
                        by_size[size].append((entry.path, entry.name, st.st_mtime))
    except OSError:
        pass

    def _walk_sub(sub_root: str) -> tuple[dict[int, list[tuple[str, str, float]]], int, int, bool]:
        nonlocal shared_dirs, shared_files
        local_map: dict[int, list[tuple[str, str, float]]] = defaultdict(list)
        local_files = 0
        local_dirs = 0
        last_reported_files = 0

        def _on_dir(count: int, cur_dir: str) -> None:
            nonlocal local_dirs, last_reported_files, shared_dirs, shared_files
            delta_d = count - local_dirs
            local_dirs = count
            if progress_fn is not None and (count % 64 == 0):
                delta_f = local_files - last_reported_files
                last_reported_files = local_files
                with progress_lock:
                    shared_dirs += delta_d
                    shared_files += delta_f
                    progress_fn(shared_dirs, shared_files, cur_dir)
            elif delta_d:
                with progress_lock:
                    shared_dirs += delta_d

        for name, path, size, _attrs, mtime in fast_iter_files(
            sub_root,
            cancel=token,
            deadline=deadline,
            on_dir=_on_dir,
        ):
            local_files += 1
            if size >= min_size_bytes and size > 0:
                local_map[size].append((path, name, mtime))
        trunc = (token is not None and token.stopped) or (
            deadline is not None and time.monotonic() >= deadline
        )
        return local_map, local_files, local_dirs, trunc

    if subdirs and not result.truncated:
        if len(subdirs) == 1:
            lmap, lf, ld, ltrunc = _walk_sub(subdirs[0])
            for sz, entries in lmap.items():
                by_size[sz].extend(entries)
            result.scanned_files += lf
            result.scanned_dirs += ld
            result.truncated = result.truncated or ltrunc
        else:
            workers = min(4, max(2, os.cpu_count() or 2), len(subdirs))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="adc-dup") as ex:
                futs = [ex.submit(_walk_sub, d) for d in subdirs]
                for fut in as_completed(futs):
                    lmap, lf, ld, ltrunc = fut.result()
                    for sz, entries in lmap.items():
                        by_size[sz].extend(entries)
                    result.scanned_files += lf
                    result.scanned_dirs += ld
                    if ltrunc:
                        result.truncated = True

    # Discard non-colliding sizes
    size_candidates: list[tuple[int, str, str, float]] = [
        (size, path, name, mtime)
        for size, files in by_size.items()
        if len(files) >= 2
        for path, name, mtime in files
    ]

    # Phase 2: Head+tail 4 KB fingerprint (parallelized; OpenSSL SHA-256 releases GIL)
    by_header: dict[tuple[int, bytes], list[tuple[str, str, float]]] = defaultdict(list)

    def _hdr_task(item: tuple[int, str, str, float]) -> tuple[int, bytes, str, str, float] | None:
        if token is not None and token.stopped:
            return None
        if deadline is not None and time.monotonic() >= deadline:
            return None
        sz, path, name, mtime = item
        try:
            digest = _read_header_hash(path, sz)
            return sz, digest, path, name, mtime
        except OSError:
            return None

    if size_candidates and not result.truncated:
        if len(size_candidates) <= 4:
            for item in size_candidates:
                if (token is not None and token.stopped) or (
                    deadline is not None and time.monotonic() >= deadline
                ):
                    result.truncated = True
                    break
                out = _hdr_task(item)
                if out is not None:
                    sz, digest, path, name, mtime = out
                    by_header[(sz, digest)].append((path, name, mtime))
        else:
            workers = min(4, max(2, os.cpu_count() or 2))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="adc-hdr") as ex:
                hfuts = [ex.submit(_hdr_task, item) for item in size_candidates]
                for hfut in as_completed(hfuts):
                    if (token is not None and token.stopped) or (
                        deadline is not None and time.monotonic() >= deadline
                    ):
                        result.truncated = True
                        for h_pend in hfuts:
                            h_pend.cancel()
                        break
                    hdr_out = hfut.result()
                    if hdr_out is not None:
                        sz, digest, path, name, mtime = hdr_out
                        by_header[(sz, digest)].append((path, name, mtime))
        if (token is not None and token.stopped) or (
            deadline is not None and time.monotonic() >= deadline
        ):
            result.truncated = True

    # Discard non-colliding header groups
    header_candidates: list[tuple[int, str, str, float]] = [
        (sz, path, name, mtime)
        for (sz, _hdr), files in by_header.items()
        if len(files) >= 2
        for path, name, mtime in files
    ]

    # Phase 3: Full streaming SHA-256 hash (parallelized across 4 threads)
    by_full_hash: dict[tuple[int, str], list[tuple[str, str, float]]] = defaultdict(list)

    def _full_task(item: tuple[int, str, str, float]) -> tuple[int, str, str, str, float] | None:
        if token is not None and token.stopped:
            return None
        if deadline is not None and time.monotonic() >= deadline:
            return None
        sz, path, name, mtime = item
        try:
            full_h = _compute_full_hash(path, token, deadline)
            if not full_h:
                return None
            return sz, full_h, path, name, mtime
        except OSError:
            return None

    if header_candidates and not result.truncated:
        if len(header_candidates) <= 4:
            for item in header_candidates:
                if (token is not None and token.stopped) or (
                    deadline is not None and time.monotonic() >= deadline
                ):
                    result.truncated = True
                    break
                out_f = _full_task(item)
                if out_f is not None:
                    sz, fh, path, name, mtime = out_f
                    by_full_hash[(sz, fh)].append((path, name, mtime))
        else:
            workers = min(4, max(2, os.cpu_count() or 2))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="adc-sha") as ex:
                sfuts = [ex.submit(_full_task, item) for item in header_candidates]
                for sfut in as_completed(sfuts):
                    if (token is not None and token.stopped) or (
                        deadline is not None and time.monotonic() >= deadline
                    ):
                        result.truncated = True
                        for s_pend in sfuts:
                            s_pend.cancel()
                        break
                    sha_out = sfut.result()
                    if sha_out is not None:
                        sz, fh, path, name, mtime = sha_out
                        by_full_hash[(sz, fh)].append((path, name, mtime))
        if (token is not None and token.stopped) or (
            deadline is not None and time.monotonic() >= deadline
        ):
            result.truncated = True

    # Build DuplicateGroups
    groups: list[DuplicateGroup] = []
    for (size, f_hash), files in by_full_hash.items():
        if len(files) < 2:
            continue

        # Sort items: earliest modified time first (older = candidate to keep)
        # If mtimes match, sort by shortest path length
        sorted_files = sorted(files, key=lambda x: (x[2], len(x[0]), x[0]))

        items: list[DuplicateItem] = []
        for i, (path, name, mtime) in enumerate(sorted_files):
            # First item (oldest) is suggested to keep
            suggested_keep = (i == 0)
            items.append(DuplicateItem(
                name=name,
                path=path,
                size=size,
                mtime=mtime,
                suggested_keep=suggested_keep,
            ))

        wasted = size * (len(items) - 1)
        groups.append(DuplicateGroup(
            group_id=_node_id(),
            size=size,
            wasted_size=wasted,
            hash=f_hash,
            items=items,
        ))

    # Sort groups descending by wasted space
    groups.sort(key=lambda g: -g.wasted_size)
    result.groups = groups[:limit_groups]
    result.total_wasted = sum(g.wasted_size for g in result.groups)
    result.elapsed_s = time.monotonic() - t0
    return result
