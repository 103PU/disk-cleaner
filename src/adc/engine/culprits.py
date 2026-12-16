r"""Live Volume Space-Hog & Recent Bloat Diagnosis.

Answers "why is my disk full and what just grew?" in under ~2 seconds without
walking the entire OS partition from scratch. Probes known high-churn hotspots
(AI agent homes, developer caches, Docker/WSL VHDXs, browser/app data, root
system files, Recycle Bin) in parallel and scans user-profile writes over the
requested recent window.

Strictly stdlib-only (preserves ``tests/test_layering.py``). Every returned
item carries an opaque 12-hex ``node_id``; raw paths stay in Python when the
bridge registers ``node_id -> path`` for ``explore_reveal`` (SEC-02).
"""

from __future__ import annotations

import contextlib
import os
import stat
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from .fsutil import FILE_ATTRIBUTE_REPARSE_POINT, is_reparse, walk_size
from .jobs import CancelToken
from .volumes import fixed_volumes, volume_letter

MIN_HOG_BYTES: Final = 16 * 1024 * 1024
MIN_RECENT_FILE_BYTES: Final = 10 * 1024 * 1024
PER_FOLDER_BUDGET_S: Final = 0.85
RECENT_SCAN_BUDGET_S: Final = 1.8

_SKIP_RECENT_DIRS: Final[frozenset[str]] = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "$recycle.bin",
        "system volume information",
        "node_modules",
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "application data",
        "local settings",
        "my documents",
        "cookies",
        "nethood",
        "printhood",
        "recent",
        "sendto",
        "start menu",
        "templates",
    }
)

_AI_NAMES: Final[frozenset[str]] = frozenset(
    {
        ".gemini",
        ".codex",
        ".claude",
        ".grok",
        ".qoder",
        ".qodersec",
        ".headroom",
        ".copilot",
        ".agents",
        "antigravity-archive",
        "kiro-cli",
        "kiro",
        "devin",
        "agy",
        "orca",
        "9router",
        "cursor",
        "windsurf",
        "zed",
        "claude",
        "ollama",
        "huggingface",
        "ms-playwright",
    }
)

_DEV_NAMES: Final[frozenset[str]] = frozenset(
    {
        "npm-cache",
        "npm",
        "pnpm",
        ".pnpm-store",
        "uv",
        "puccinialin",
        "pip",
        "nuget",
        ".nuget",
        ".cargo",
        ".gradle",
        ".m2",
        "jetbrains",
        "python",
        "azurefunctionstools",
        "code",
        ".vscode",
        ".local",
        ".cache",
        "node_modules",
        "pipx",
        ".dotnet",
    }
)

_DOCKER_NAMES: Final[frozenset[str]] = frozenset(
    {"docker", "docker desktop", "wsl", "packages"}
)

_SYSTEM_NAMES: Final[frozenset[str]] = frozenset(
    {
        "pagefile.sys",
        "hiberfil.sys",
        "swapfile.sys",
        "$recycle.bin",
        "windows",
        "temp",
        "intel",
        "nvidia",
        "amd",
    }
)


def _node_id() -> str:
    return uuid.uuid4().hex[:12]


def _classify_hog(name: str, path: str, is_file: bool) -> tuple[str, str, str, str]:
    """Return ``(category, action_route, hint_vi, hint_en)`` for a disk hog."""
    low = name.lower()
    norm = path.lower()
    if low == "$recycle.bin":
        return (
            "system",
            "clean",
            "Thùng rác chứa tệp đã xoá nhưng chưa giải phóng ổ — dọn ở mục Dọn dẹp.",
            "Recycle Bin holds deleted files not yet freed — empty in Clean.",
        )
    if low in ("pagefile.sys", "hiberfil.sys", "swapfile.sys"):
        return (
            "system",
            "none",
            "File bộ nhớ ảo/ngủ đông hệ thống Windows (không xoá thủ công).",
            "Windows virtual memory / hibernation system file (do not delete manually).",
        )
    if is_file and low.endswith(".dmp"):
        return (
            "system",
            "clean",
            "File dump lỗi hệ thống/ứng dụng — có thể xoá nếu không cần debug.",
            "Crash / debug dump file — safe to delete if no longer debugging.",
        )
    if low in _DOCKER_NAMES or "docker" in norm or low.endswith(".vhdx"):
        return (
            "docker_wsl",
            "clean",
            "Dữ liệu Docker/WSL VHDX không tự co lại — cần tắt Docker rồi nén VHDX.",
            "Docker/WSL virtual disk does not auto-shrink — stop Docker and compact VHDX.",
        )
    if (
        low in _AI_NAMES
        or ".gemini" in norm
        or ".codex" in norm
        or ".grok" in norm
        or "antigravity" in norm
        or "9router" in norm
    ):
        return (
            "ai_agent",
            "agents",
            "Dữ liệu / bản cũ / log AI Agent — kiểm tra và dọn ở tab AI & Brain.",
            "AI Agent sessions, old versions, or logs — inspect & clean in AI & Brain.",
        )
    if low in _DEV_NAMES or "cache" in low or low in ("_npx", "temp"):
        return (
            "dev_cache",
            "clean",
            "Cache / gói công cụ lập trình — dọn triệt để ở mục Dọn dẹp.",
            "Developer package/build cache — reclaim thoroughly in Clean.",
        )
    if low in _SYSTEM_NAMES or "shadercache" in norm or "locallow\\intel" in norm:
        return (
            "system",
            "clean",
            "Cache shader / hệ thống Windows — có thể dọn trong mục Dọn dẹp.",
            "Windows / GPU shader cache — reclaimable from Clean.",
        )
    return (
        "browser_app",
        "none",
        "Dữ liệu ứng dụng hoặc hồ sơ trình duyệt — mở thư mục để kiểm tra chi tiết.",
        "Application or browser profile data — open folder to inspect details.",
    )


@dataclass(frozen=True)
class SpaceHog:
    node_id: str
    name: str
    path: str
    size: int
    files: int
    truncated: bool
    category: str
    action_route: str
    hint_vi: str
    hint_en: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "name": self.name,
            "path": self.path,
            "size": self.size,
            "files": self.files,
            "truncated": self.truncated,
            "category": self.category,
            "action_route": self.action_route,
            "hint_vi": self.hint_vi,
            "hint_en": self.hint_en,
        }


@dataclass(frozen=True)
class RecentGrowthFile:
    node_id: str
    name: str
    path: str
    parent_label: str
    size: int
    mtime: float
    age_minutes: float
    category: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "name": self.name,
            "path": self.path,
            "parent_label": self.parent_label,
            "size": self.size,
            "mtime": self.mtime,
            "age_minutes": round(self.age_minutes, 1),
            "category": self.category,
        }


@dataclass
class CulpritReport:
    volume: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    free_pct: float
    recent_hours: float
    elapsed_s: float
    top_hogs: list[SpaceHog] = field(default_factory=list)
    recent_growth: list[RecentGrowthFile] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "volume": self.volume,
            "total_bytes": self.total_bytes,
            "used_bytes": self.used_bytes,
            "free_bytes": self.free_bytes,
            "free_pct": self.free_pct,
            "recent_hours": self.recent_hours,
            "elapsed_s": round(self.elapsed_s, 2),
            "top_hogs": [h.as_dict() for h in self.top_hogs],
            "recent_growth": [r.as_dict() for r in self.recent_growth],
        }


def _is_reparse_safe(path: str) -> bool:
    try:
        is_junc = getattr(os.path, "isjunction", None)
        if callable(is_junc) and bool(is_junc(path)):
            return True
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        return stat.S_ISLNK(st.st_mode) or bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return True


def _collect_hog_candidates(vol_letter: str, vol_root: str) -> list[tuple[str, str, bool]]:
    """Return deduplicated ``(display_name, path, is_file)`` hotspots on *vol_letter*."""
    out: list[tuple[str, str, bool]] = []
    seen: set[str] = set()

    def _add(label: str, path: str, is_file: bool) -> None:
        if not path or not os.path.exists(path):
            return
        if _is_reparse_safe(path):
            return
        if volume_letter(path).upper() != vol_letter:
            return
        try:
            key = os.path.normcase(os.path.realpath(path))
        except OSError:
            key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            return
        seen.add(key)
        out.append((label, path, is_file))

    # 1. Root system files & Recycle Bin on this volume
    for fname in ("pagefile.sys", "hiberfil.sys", "swapfile.sys"):
        fpath = os.path.join(vol_root, fname)
        if Path(fpath).is_file():
            _add(fname, fpath, True)
    with contextlib.suppress(OSError), os.scandir(vol_root) as it:
        for entry in it:
            low = entry.name.lower()
            if entry.is_file(follow_symlinks=False) and low.endswith(".dmp"):
                _add(entry.name, entry.path, True)
    rbin = os.path.join(vol_root, "$Recycle.Bin")
    if os.path.isdir(rbin):
        _add("$Recycle.Bin", rbin, False)

    # 2. User profile & AppData hotspots if they live on this volume
    home = os.path.expanduser("~")
    if home and os.path.isdir(home) and volume_letter(home).upper() == vol_letter:
        with contextlib.suppress(OSError), os.scandir(home) as it:
            for entry in it:
                low = entry.name.lower()
                if low in ("appdata", "application data", "local settings", "ntuser.dat"):
                    continue
                if entry.is_dir(follow_symlinks=False) and not _is_reparse_safe(entry.path):
                    _add(entry.name, entry.path, False)

        # Drill specific high-value AppData containers
        containers: list[tuple[str, str]] = []
        local_app = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        roam_app = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        local_low = os.path.join(home, "AppData", "LocalLow")
        containers.extend(
            [
                ("AppData\\Local", local_app),
                ("AppData\\Roaming", roam_app),
                ("AppData\\LocalLow", local_low),
            ]
        )
        for prefix, container in containers:
            if not os.path.isdir(container) or volume_letter(container).upper() != vol_letter:
                continue
            with contextlib.suppress(OSError), os.scandir(container) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False) and not _is_reparse_safe(entry.path):
                        _add(f"{prefix}\\{entry.name}", entry.path, False)
    else:
        # Non-OS volume: top-level folders directly on <vol>:\
        with contextlib.suppress(OSError), os.scandir(vol_root) as it:
            for entry in it:
                if entry.name.lower() in ("$recycle.bin", "system volume information"):
                    continue
                if entry.is_dir(follow_symlinks=False) and not _is_reparse_safe(entry.path):
                    _add(entry.name, entry.path, False)

    return out


def _measure_one_hog(
    label: str, path: str, is_file: bool, budget_s: float
) -> SpaceHog | None:
    try:
        if is_file:
            sz = Path(path).stat().st_size
            files = 1
            truncated = False
        else:
            w = walk_size(path, cancel=CancelToken(budget_s), size_on_disk=False)
            sz = w.size
            files = w.files
            truncated = w.truncated
    except OSError:
        return None
    if sz < MIN_HOG_BYTES:
        return None
    leaf = os.path.basename(os.path.normpath(path)) or label
    cat, route, hint_vi, hint_en = _classify_hog(leaf, path, is_file)
    return SpaceHog(
        node_id=_node_id(),
        name=label,
        path=os.path.abspath(path),
        size=sz,
        files=files,
        truncated=truncated,
        category=cat,
        action_route=route,
        hint_vi=hint_vi,
        hint_en=hint_en,
    )


def _scan_recent_growth(
    vol_letter: str,
    vol_root: str,
    *,
    now: float,
    recent_hours: float,
    recent_n: int,
    budget_s: float,
) -> list[RecentGrowthFile]:
    cutoff = now - max(0.25, recent_hours) * 3600.0
    deadline = time.monotonic() + budget_s
    hits: list[RecentGrowthFile] = []
    seen: set[str] = set()

    roots: list[str] = []
    home = os.path.expanduser("~")
    if home and os.path.isdir(home) and volume_letter(home).upper() == vol_letter:
        roots.append(home)
    else:
        roots.append(vol_root)

    # Also check root *.dmp on the volume
    with contextlib.suppress(OSError), os.scandir(vol_root) as it:
        for entry in it:
            if entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".dmp"):
                with contextlib.suppress(OSError):
                    st = entry.stat(follow_symlinks=False)
                    if st.st_size >= MIN_RECENT_FILE_BYTES and st.st_mtime >= cutoff:
                        real = os.path.normcase(os.path.realpath(entry.path))
                        seen.add(real)
                        hits.append(
                            RecentGrowthFile(
                                node_id=_node_id(),
                                name=entry.name,
                                path=os.path.abspath(entry.path),
                                parent_label=vol_root,
                                size=st.st_size,
                                mtime=st.st_mtime,
                                age_minutes=max(0.0, (now - st.st_mtime) / 60.0),
                                category="system",
                            )
                        )

    stack: list[tuple[str, int]] = [(r, 0) for r in roots]
    while stack:
        if time.monotonic() >= deadline:
            break
        cur, depth = stack.pop()
        try:
            scanner = os.scandir(cur)
        except OSError:
            continue
        with scanner:
            for entry in scanner:
                if time.monotonic() >= deadline:
                    break
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_reparse(entry, getattr(st, "st_file_attributes", 0)):
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if entry.name.lower() in _SKIP_RECENT_DIRS:
                        continue
                    if depth < 6:
                        stack.append((entry.path, depth + 1))
                elif stat.S_ISREG(st.st_mode):
                    if st.st_size < MIN_RECENT_FILE_BYTES or st.st_mtime < cutoff:
                        continue
                    try:
                        real = os.path.normcase(os.path.realpath(entry.path))
                    except OSError:
                        real = os.path.normcase(entry.path)
                    if real in seen:
                        continue
                    seen.add(real)
                    parent = os.path.dirname(entry.path)
                    parent_lbl = os.path.basename(parent) or parent
                    cat, _, _, _ = _classify_hog(parent_lbl, entry.path, True)
                    hits.append(
                        RecentGrowthFile(
                            node_id=_node_id(),
                            name=entry.name,
                            path=os.path.abspath(entry.path),
                            parent_label=parent_lbl,
                            size=st.st_size,
                            mtime=st.st_mtime,
                            age_minutes=max(0.0, (now - st.st_mtime) / 60.0),
                            category=cat,
                        )
                    )

    hits.sort(key=lambda r: (-r.size, r.age_minutes))
    return hits[:recent_n]


def diagnose_volume_culprits(
    volume_id: str,
    *,
    recent_hours: float = 6.0,
    top_n: int = 12,
    recent_n: int = 10,
    budget_s: float = 6.0,
) -> CulpritReport:
    """Measure top space hogs and recently grown large files on *volume_id*."""
    t0 = time.monotonic()
    now = time.time()
    letter = volume_id.strip().rstrip(":\\/").upper()
    vols = fixed_volumes()
    matched = next((v for v in vols if v.letter.upper() == letter), None)
    if matched is None:
        raise ValueError(f"volume {letter}: not found")

    candidates = _collect_hog_candidates(letter, matched.root)
    per_budget = min(PER_FOLDER_BUDGET_S, max(0.25, budget_s / 6.0))
    hogs: list[SpaceHog] = []

    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="adc-culp") as pool:
        recent_fut = pool.submit(
            _scan_recent_growth,
            letter,
            matched.root,
            now=now,
            recent_hours=recent_hours,
            recent_n=recent_n,
            budget_s=min(RECENT_SCAN_BUDGET_S, budget_s),
        )
        hog_futs = [
            pool.submit(_measure_one_hog, lbl, pth, is_f, per_budget)
            for lbl, pth, is_f in candidates
        ]
        for fut in hog_futs:
            if time.monotonic() - t0 > budget_s + 1.5:
                break
            item = fut.result()
            if item is not None:
                hogs.append(item)
        recent_files = recent_fut.result()

    hogs.sort(key=lambda h: (-h.size, h.name.lower()))
    return CulpritReport(
        volume=letter,
        total_bytes=matched.total,
        used_bytes=matched.used,
        free_bytes=matched.free,
        free_pct=round(matched.free_pct, 2),
        recent_hours=recent_hours,
        elapsed_s=time.monotonic() - t0,
        top_hogs=hogs[:top_n],
        recent_growth=recent_files,
    )
