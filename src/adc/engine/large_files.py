r"""Large Files Hunter (v2.5.0 / SPEC 6.2 extension).

Scans directories or whole volumes for files exceeding a size threshold (e.g. >100 MB,
>500 MB, >1 GB), categorized into media, archives, installers, and documents.
"""

from __future__ import annotations

import os
import stat
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Final

from .fsutil import allocated_size, fast_iter_files, is_reparse
from .jobs import CancelToken

MEDIA_EXTS: Final[frozenset[str]] = frozenset({
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
    ".mp3", ".wav", ".flac", ".aac", ".ogg", ".wma",
})

ARCHIVE_EXTS: Final[frozenset[str]] = frozenset({
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz",
    ".iso", ".img", ".vhd", ".vhdx", ".vmdk", ".qcow2",
})

INSTALLER_EXTS: Final[frozenset[str]] = frozenset({
    ".exe", ".msi", ".pkg", ".deb", ".rpm", ".dmg", ".appx", ".msix",
})

DOCUMENT_EXTS: Final[frozenset[str]] = frozenset({
    ".pdf", ".docx", ".xlsx", ".pptx", ".psd", ".ai", ".sketch", ".fig",
})


def _ext_lower(name: str) -> str:
    dot = name.rfind(".")
    if dot <= 0:
        return ""
    return name[dot:].lower()


def categorize_file(name: str) -> str:
    """Classify a file name into a human-readable storage category."""
    ext = _ext_lower(name)
    if ext in MEDIA_EXTS:
        return "media"
    if ext in ARCHIVE_EXTS:
        return "archive"
    if ext in INSTALLER_EXTS:
        return "installer"
    if ext in DOCUMENT_EXTS:
        return "document"
    return "other"


def _node_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass(frozen=True)
class LargeFile:
    """One file identified by the Large Files Hunter."""

    name: str
    path: str
    size: int
    category: str
    ext: str
    node_id: str = field(default_factory=_node_id)
    allocated_size: int | None = None
    mtime: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "name": self.name,
            "path": self.path,
            "size": self.size,
            "allocated_size": self.allocated_size,
            "category": self.category,
            "ext": self.ext,
            "mtime": self.mtime,
        }


@dataclass
class LargeFilesResult:
    """Result of a Large Files scan."""

    root: str
    files: list[LargeFile] = field(default_factory=list)
    scanned_files: int = 0
    scanned_dirs: int = 0
    total_size: int = 0
    truncated: bool = False
    elapsed_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "files": [f.as_dict() for f in self.files],
            "scanned_files": self.scanned_files,
            "scanned_dirs": self.scanned_dirs,
            "total_size": self.total_size,
            "truncated": self.truncated,
            "elapsed_s": self.elapsed_s,
        }


def find_large_files(
    root: str,
    *,
    min_size_bytes: int = 100 * 1024 * 1024,
    limit: int = 100,
    token: CancelToken | None = None,
    budget_s: float | None = None,
    measure_on_disk: bool = True,
    progress_fn: Callable[[int, int, str], None] | None = None,
) -> LargeFilesResult:
    """Walk root using fast Win32/parallel traversal and find the top largest files."""
    t0 = time.monotonic()
    deadline = None if budget_s is None else t0 + budget_s
    abs_root = os.path.abspath(root)
    result = LargeFilesResult(root=abs_root)

    if token is not None and token.stopped:
        result.truncated = True
        result.elapsed_s = time.monotonic() - t0
        return result

    found_files: list[LargeFile] = []
    subdirs: list[str] = []
    progress_lock = threading.Lock()
    shared_dirs = 1
    shared_files = 0

    # List immediate level once so top-level subtrees can be fanned out across workers.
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
                    if size >= min_size_bytes:
                        alloc = (
                            allocated_size(entry.path, attrs, size)
                            if measure_on_disk
                            else size
                        )
                        ext = _ext_lower(entry.name)
                        found_files.append(
                            LargeFile(
                                name=entry.name,
                                path=entry.path,
                                size=size,
                                allocated_size=alloc,
                                category=categorize_file(entry.name),
                                ext=ext,
                                mtime=st.st_mtime,
                            )
                        )
    except OSError:
        pass

    def _scan_subtree(sub_root: str) -> tuple[list[LargeFile], int, int, bool]:
        nonlocal shared_dirs, shared_files
        local_hits: list[LargeFile] = []
        local_files = 0
        local_dirs = 0
        last_reported_files = 0
        local_trunc = False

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

        for name, path, size, attrs, mtime in fast_iter_files(
            sub_root,
            cancel=token,
            deadline=deadline,
            on_dir=_on_dir,
        ):
            local_files += 1
            if size >= min_size_bytes:
                alloc = allocated_size(path, attrs, size) if measure_on_disk else size
                ext = _ext_lower(name)
                local_hits.append(
                    LargeFile(
                        name=name,
                        path=path,
                        size=size,
                        allocated_size=alloc,
                        category=categorize_file(name),
                        ext=ext,
                        mtime=mtime,
                    )
                )
        if (token is not None and token.stopped) or (
            deadline is not None and time.monotonic() >= deadline
        ):
            local_trunc = True
        return local_hits, local_files, local_dirs, local_trunc

    if subdirs and not result.truncated:
        if len(subdirs) == 1:
            hits, f_cnt, d_cnt, trunc = _scan_subtree(subdirs[0])
            found_files.extend(hits)
            result.scanned_files += f_cnt
            result.scanned_dirs += d_cnt
            result.truncated = result.truncated or trunc
        else:
            workers = min(4, max(2, os.cpu_count() or 2), len(subdirs))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="adc-lg") as ex:
                futs = [ex.submit(_scan_subtree, d) for d in subdirs]
                for fut in as_completed(futs):
                    hits, f_cnt, d_cnt, trunc = fut.result()
                    found_files.extend(hits)
                    result.scanned_files += f_cnt
                    result.scanned_dirs += d_cnt
                    if trunc:
                        result.truncated = True

    # Sort descending by size, then alphabetically by name
    found_files.sort(key=lambda f: (-f.size, f.name.lower()))
    result.files = found_files[:limit]
    result.total_size = sum(f.size for f in result.files)
    result.elapsed_s = time.monotonic() - t0
    return result
