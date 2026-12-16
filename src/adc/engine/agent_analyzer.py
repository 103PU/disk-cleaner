r"""Smart AI Agent Brain & Artifact Search and Multi-Signal Analyzer.

Solves the core limitation of mtime-only cleanup for AI coding agents:
relying on modification timestamps alone misses massive newly-dumped machine logs
(e.g. 150 MB of ``.system_generated/logs`` or ``events.jsonl`` in a finished
session from two hours ago) while risking valuable curated artifacts (e.g. an
older ``architecture.md``, handoff note, skill, or active workspace config).

Discovery runs in two complementary tracks:

1. **Known agent ecosystems** (Antigravity/agy, Codex, Claude Code, GitHub
   Copilot CLI, Kiro CLI, Qoder, Orca, Cursor, Windsurf, Cline/Roo, VS Code
   Copilot Chat, OpenCode, and MCP browser/desktop caches) — with surgical
   splitting of machine-generated bloat (``.system_generated``, ``events.jsonl``,
   ``rewind-file-snapshots``, ``.tmp``, ``logs``) away from human-authored
   markdown/plans/configs/binaries.
2. **Structural & content-based heuristic discovery** across optional project
   roots / custom folders so unknown or workspace-local agent brain/scratch
   folders and giant AI JSONL transcripts are also found and scored accurately.

Every finding is evaluated with 7 signals (payload composition, liveness/locks,
workspace linkage & orphan detection, artifact role, size impact, staleness,
and Guard safety) to produce a transparent 0..100 reclaimability score,
recommendation tier (``safe_clean`` | ``review`` | ``keep``), and bilingual
reasons.

Deletion is strictly two-stage (preview -> single-use TTL token -> execute),
opaque ``node_id``-only at the bridge boundary (SEC-02), and gated by
:class:`~adc.engine.guard.Guard` + live lock re-verification before touching
any file.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from . import platform_win as win
from .audit import get as get_logger
from .cleaner import ExpiredPlanError, SpentPlanError, UnknownPlanError
from .fsutil import FILE_ATTRIBUTE_REPARSE_POINT, allocated_size, is_reparse
from .guard import Guard, GuardError
from .jobs import CancelToken
from .settings import Settings
from .settings import load as load_settings
from .strategies import CleanContext, HardDelete, remove_dir
from .sweeper import discover_project_roots
from .volumes import volume_letter

_log = get_logger("agent_analyzer")

# Fresh writes within this window are treated as live/active even without a lock file.
ACTIVE_WRITE_WINDOW_S: Final = 15 * 60
PLAN_TTL_S: Final = 600.0
MAX_LIVE_PLANS: Final = 8
MAX_HEURISTIC_DEPTH: Final = 5
MAX_WALK_ENTRIES: Final = 80_000
DEFAULT_BUDGET_S: Final = 60.0

# UUID pattern for session/brain folders (e.g. a2f60381-1d80-4cd9-a657-8ac78661c025)
_UUID_RE: Final = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
# Versioned binary pattern (e.g. chat-cli-2.37.1.exe)
_VERSIONED_EXE_RE: Final = re.compile(
    r"^([a-z0-9._-]+?)[-_]v?(\d+(?:\.\d+){1,3})\.exe$",
    re.IGNORECASE,
)
# Pure semantic-version file/directory name (e.g. 2.1.332, 3000.16.16, 2.1.332.exe)
_SEMVER_ENTRY_RE: Final = re.compile(
    r"^v?(\d+(?:\.\d+){1,3})(?:\.exe)?$",
    re.IGNORECASE,
)
# Leftover updater backup binaries on Windows (e.g. agy.exe.1797413290.old, grok.exe.old)
_OLD_BACKUP_BIN_RE: Final = re.compile(
    r"^([a-z0-9._-]+)\.exe(?:\.[0-9]+)?\.old$",
    re.IGNORECASE,
)

# Directories to never descend into during heuristic project scanning
_HEURISTIC_SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        "node_modules",
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        "target",
        "dist",
        "build",
        "bin",
        "obj",
        ".next",
        ".nuxt",
        "windows",
        "program files",
        "program files (x86)",
        "$recycle.bin",
        "system volume information",
    }
)

# Candidate folder names for heuristic discovery in project/custom trees
_HEURISTIC_BRAIN_NAMES: Final[frozenset[str]] = frozenset(
    {
        "brain",
        ".system_generated",
        ".agy",
        ".antigravity",
        "session-state",
        "agent-logs",
        ".agent-logs",
        ".claude",
        ".codex",
        ".gemini",
        "antigravity-archive",
    }
)

# File extensions & names for payload composition classification
_GENERATED_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".system_generated",
        "logs",
        "log",
        "steps",
        "tasks",
        "messages",
        "crashes",
        "tmp",
        ".tmp",
        "cache",
        "paste-cache",
        "shell-snapshots",
        "rewind-file-snapshots",
        "checkpoints",
        "scratch",
    }
)
_GENERATED_EXTS: Final[frozenset[str]] = frozenset(
    {".log", ".tmp", ".bak", ".dmp", ".trace", ".lock", ".pid", ".part"}
)
_TRANSCRIPT_EXTS: Final[frozenset[str]] = frozenset(
    {".jsonl", ".pb", ".db", ".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm"}
)
_KNOWLEDGE_EXTS: Final[frozenset[str]] = frozenset(
    {".md", ".markdown", ".rst", ".txt", ".yaml", ".yml", ".toml"}
)
_BINARY_EXTS: Final[frozenset[str]] = frozenset(
    {".exe", ".dll", ".pyd", ".so", ".dylib", ".node", ".msi"}
)
_MEDIA_EXTS: Final[frozenset[str]] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".mp4", ".webm", ".wav", ".mp3"}
)
_KNOWLEDGE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "architecture.md",
        "system-state.md",
        "plan.md",
        "task.md",
        "implementation_plan.md",
        "walkthrough.md",
        "agents.md",
        "claude.md",
        "workspace.yaml",
        "config.toml",
        "settings.json",
    }
)
# JSON keys strong-indicating an AI agent conversation/tool transcript
_AI_JSONL_MARKERS: Final[tuple[str, ...]] = (
    '"conversation_id"',
    '"tool_call"',
    '"tool_use"',
    '"tool_result"',
    '"assistant"',
    '"session_id"',
    '"turn_id"',
    '"parentUuid"',
    '"cascade"',
    '"agent_name"',
)

AGENT_LABELS: Final[dict[str, str]] = {
    "antigravity": "Antigravity (AGY)",
    "codex": "OpenAI Codex",
    "claude": "Claude Code",
    "copilot": "GitHub Copilot",
    "kiro": "Kiro CLI",
    "qoder": "Qoder",
    "orca": "Orca",
    "grok": "Grok CLI",
    "devin": "Devin CLI",
    "headroom": "Headroom Proxy",
    "router9": "9Router",
    "zed_ai": "Zed AI Agents",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
    "cline": "Cline / Roo",
    "vscode_ai": "VS Code AI",
    "mcp": "Agent / MCP Cache",
    "generic_agent": "AI Brain / Artifact",
}


def _node_id() -> str:
    return uuid.uuid4().hex[:12]


def _parse_version(ver: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in ver.split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _is_reparse_path(path: str) -> bool:
    """Return True if *path* itself is a symlink, NTFS junction, or reparse point."""
    try:
        if Path(path).is_symlink():
            return True
        is_junc = getattr(os.path, "isjunction", None)
        if callable(is_junc) and bool(is_junc(path)):
            return True
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(st.st_mode)


def _is_safe_dir(path: str) -> bool:
    """Return True if *path* is an existing real directory (never a junction/symlink)."""
    return os.path.isdir(path) and not _is_reparse_path(path)


def _path_escapes_parent(path: str) -> bool:
    """Return True if *path* redirects outside its immediate parent directory."""
    if _is_reparse_path(path):
        return True
    abs_p = os.path.abspath(path)
    parent = os.path.dirname(abs_p)
    if not parent or parent == abs_p:
        return True
    try:
        real_p = os.path.normcase(os.path.realpath(abs_p))
        real_parent = os.path.normcase(os.path.realpath(parent))
    except OSError:
        return True
    if real_p == real_parent:
        return True
    prefix = real_parent if real_parent.endswith(os.sep) else real_parent + os.sep
    return not real_p.startswith(prefix)


def _is_same_or_descendant(candidate_norm: str, ancestor_norm: str) -> bool:
    if candidate_norm == ancestor_norm:
        return True
    prefix = ancestor_norm if ancestor_norm.endswith(os.sep) else ancestor_norm + os.sep
    return candidate_norm.startswith(prefix)


def _has_seen_descendant(dir_norm: str, seen_paths: set[str]) -> bool:
    prefix = dir_norm if dir_norm.endswith(os.sep) else dir_norm + os.sep
    return any(s == dir_norm or s.startswith(prefix) for s in seen_paths)


def _is_sqlite_sidecar(filename: str) -> bool:
    low = filename.lower()
    return low.endswith((".db-wal", ".db-shm", ".db-journal", ".sqlite-wal", ".sqlite-shm"))


def _is_windows() -> bool:
    """Return True when running with active Win32 semantics (mockable in tests)."""
    return sys.platform == "win32" and win.IS_WINDOWS


def _safe_int(val: object, default: int = 0) -> int:
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, float | str):
        try:
            return int(val)
        except (TypeError, ValueError, OverflowError):
            return default
    return default


def _path_volume_key(path: str) -> str:
    """Return normalized drive letter (e.g. ``'C'``) or ``'/'`` for POSIX absolute paths."""
    if path.startswith("/") and not (
        len(path) >= 3 and path[1].isalpha() and path[2] == ":"
    ):
        return "/"
    ltr = volume_letter(path).upper()
    if ltr:
        return ltr
    if not _is_windows():
        return "/"
    return ""


def _sqlite_ro_uri(db_path: str) -> str:
    """Encode *db_path* as a valid RFC 8089 SQLite read-only ``file:`` URI.

    Percent-encodes spaces, ``#``, ``?``, ``%``, and Unicode characters so
    SQLite URI parsing never truncates or misinterprets %USERPROFILE% paths.
    """
    abs_path = Path(os.path.abspath(db_path))
    try:
        uri = abs_path.resolve().as_uri()
    except (OSError, ValueError):
        uri = abs_path.as_uri()
    return f"{uri}?mode=ro"


@contextlib.contextmanager
def _open_sqlite_ro(db_path: str, *, timeout: float = 1.5) -> Iterator[sqlite3.Connection]:
    """Open *db_path* read-only with properly encoded URI and guaranteed handle close."""
    uri = _sqlite_ro_uri(db_path)
    con: sqlite3.Connection
    try:
        con = sqlite3.connect(uri, uri=True, timeout=timeout)
    except (sqlite3.OperationalError, ValueError) as exc:
        msg = str(exc).lower()
        # Only fall back when SQLite rejects the URI itself (not when DB is locked/busy).
        if isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg):
            raise
        con = sqlite3.connect(db_path, timeout=timeout)
        try:
            con.execute("PRAGMA query_only = ON")
        except sqlite3.Error:
            con.close()
            raise
    try:
        yield con
    finally:
        con.close()


def _posix_pid_lock_alive(path: str) -> bool:
    """Inspect a POSIX ``.lock`` file for a live process PID (plain integer or JSON)."""
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            raw = fh.read(512).strip()
    except OSError:
        return False
    if not raw:
        return False
    pid: int | None = None
    if raw.isdigit():
        pid = int(raw)
    elif raw.startswith("{"):
        with contextlib.suppress(ValueError, TypeError, RecursionError):
            obj = json.loads(raw)
            if isinstance(obj, dict) and isinstance(obj.get("pid"), int):
                pid = obj["pid"]
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_lock_held(path: str) -> bool:
    """Return True if *path* appears locked by another running process.

    - Windows: tests share-lock via ``Path.rename(Path)``, distinguishing active
      sharing/lock violations from vanished files or read-only media.
    - POSIX (Linux/macOS): never calls ``rename()`` (which does not detect locks
      and fails falsely on read-only filesystems); instead probes non-blocking
      ``fcntl.flock`` and live PID ``.lock`` files gracefully.
    """
    p = Path(path)
    if not p.is_file() or _is_reparse_path(path):
        return False

    if _is_windows():
        try:
            # On Windows, renaming an open-exclusively lock file onto itself fails with OSError.
            p.rename(p)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.EROFS, errno.ENOTSUP):
                return False
            winerr = getattr(exc, "winerror", None)
            # 2=FILE_NOT_FOUND, 3=PATH_NOT_FOUND, 19=ERROR_WRITE_PROTECT
            return winerr not in (2, 3, 19)
        return False

    # POSIX path: advisory flock probe on a read-only fd + PID lock liveness.
    open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, open_flags)
    except OSError:
        return False

    try:
        try:
            fcntl_mod = __import__("fcntl")
        except ImportError:
            fcntl_mod = None
        if fcntl_mod is not None:
            try:
                fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    return True
                # EROFS / ENOSYS / ENOTSUP / EOPNOTSUPP / EINVAL -> not locked
            else:
                with contextlib.suppress(OSError):
                    fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)

    if p.name.lower().endswith(".lock"):
        return _posix_pid_lock_alive(path)
    return False


def _has_active_lock_inside(folder: str) -> bool:
    """Check immediate children for actively held .lock files."""
    if not _is_safe_dir(folder):
        return False
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if (
                    entry.name.endswith(".lock")
                    and entry.is_file(follow_symlinks=False)
                    and not _is_reparse_path(entry.path)
                    and _is_lock_held(entry.path)
                ):
                    return True
    except OSError:
        return False
    return False


def _is_abs_workspace_path(val: str) -> bool:
    if not val:
        return False
    if val.startswith("/"):
        return True
    if len(val) >= 3 and val[0].isalpha() and val[1] == ":" and val[2] in ("\\", "/"):
        return True
    if val.startswith("\\\\") and len(val) >= 5:
        return True
    return os.path.isabs(val)


def _norm_workspace_path(val: str) -> str:
    if val.startswith("/") and not (len(val) >= 3 and val[1].isalpha() and val[2] == ":"):
        # Keep POSIX absolute paths with forward slashes even during POSIX simulation on Windows.
        parts = [seg for seg in val.split("/") if seg and seg != "."]
        return "/" + "/".join(parts) if parts else "/"
    return os.path.normpath(val)


def _decode_workspace_uri(raw: str) -> str | None:
    """Turn a ``file:///e%3A/PROJECT/...`` URI, raw path, or JSON list into a local path."""
    text = raw.strip()
    if not text:
        return None
    candidates: list[str] = []
    if text.startswith("["):
        with contextlib.suppress(ValueError, TypeError, RecursionError):
            parsed = json.loads(text)
            if isinstance(parsed, list):
                candidates.extend(str(item) for item in parsed if isinstance(item, str))
    if not candidates:
        unquoted = text.strip('"').strip("'")
        if unquoted.lower().startswith("file://") or _is_abs_workspace_path(unquoted):
            candidates.append(unquoted)
        else:
            candidates = [
                part.strip().strip('"').strip("'") for part in re.split(r"[\s,;]+", text)
            ]

    for cand in candidates:
        if not cand:
            continue
        if cand.lower().startswith("file://"):
            u = urllib.parse.urlparse(cand)
            raw_path = u.path
            if u.fragment:
                raw_path = f"{raw_path}#{u.fragment}"
            decoded = urllib.parse.unquote(raw_path)
            if u.netloc and u.netloc.lower() != "localhost":
                unc = f"\\\\{urllib.parse.unquote(u.netloc)}{decoded.replace('/', '\\')}"
                return os.path.normpath(unc)
            if (
                len(decoded) >= 3
                and decoded[0] == "/"
                and decoded[1].isalpha()
                and decoded[2] == ":"
            ):
                decoded = decoded[1:]
            if _is_abs_workspace_path(decoded):
                return _norm_workspace_path(decoded)
        elif _is_abs_workspace_path(cand):
            return _norm_workspace_path(cand)
    return None


def _read_workspace_yaml(path: str) -> str | None:
    """Extract cwd/workspace path from Copilot ``workspace.yaml`` without PyYAML."""
    if not Path(path).is_file() or _is_reparse_path(path):
        return None
    try:
        with open(path, encoding="utf-8-sig", errors="ignore") as fh:
            for _ in range(40):
                line = fh.readline(4096)
                if not line:
                    break
                stripped = line.strip()
                for prefix in ("cwd:", "workspace:", "root:", "path:", "git_root:"):
                    if stripped.lower().startswith(prefix):
                        val = stripped[len(prefix) :].strip().strip('"').strip("'")
                        if val and _is_abs_workspace_path(val):
                            return _norm_workspace_path(val)
    except OSError:
        return None
    return None


def _extract_cwd_from_jsonl(path: str) -> str | None:
    """Peek first few lines of a Codex/Claude JSONL transcript for its workspace ``cwd``."""
    if not Path(path).is_file() or _is_reparse_path(path):
        return None
    try:
        with open(path, encoding="utf-8-sig", errors="ignore") as fh:
            for _ in range(8):
                line = fh.readline(32768)
                if not line:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                with contextlib.suppress(ValueError, TypeError, RecursionError):
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        continue
                    for key in ("cwd", "workspace", "project_root", "projectPath"):
                        val = obj.get(key)
                        if isinstance(val, str) and _is_abs_workspace_path(val):
                            return _norm_workspace_path(val)
                    payload = obj.get("payload")
                    if isinstance(payload, dict):
                        for key in ("cwd", "workspace", "project_root"):
                            val = payload.get(key)
                            if isinstance(val, str) and _is_abs_workspace_path(val):
                                return _norm_workspace_path(val)
    except OSError:
        return None
    return None


def _looks_like_ai_jsonl(path: str) -> bool:
    """Sample first 8 KB of a .jsonl file to confirm AI agent transcript structure."""
    if _is_reparse_path(path):
        return False
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            head = fh.read(8192)
    except OSError:
        return False
    if "{" not in head:
        return False
    hits = sum(1 for marker in _AI_JSONL_MARKERS if marker in head)
    return hits >= 2


def _decode_claude_project_dir_name(folder_name: str) -> str | None:
    """Decode Claude Code's encoded project directory name (Windows or POSIX)."""
    # POSIX form: -home-alice-my-project -> /home/alice/my-project
    if folder_name.startswith("-") and len(folder_name) > 1:
        rest = folder_name[1:]
        candidate = "/" + rest.replace("-", "/")
        if os.path.isdir(candidate):
            return candidate
        parts = rest.split("-")
        cur = "/"
        idx = 0
        while idx < len(parts):
            found_seg: str | None = None
            for end in range(len(parts), idx, -1):
                seg = "-".join(parts[idx:end])
                probe = cur.rstrip("/") + "/" + seg
                if os.path.isdir(probe):
                    found_seg = seg
                    idx = end
                    break
            if found_seg is None:
                return candidate
            cur = cur.rstrip("/") + "/" + found_seg
        return cur

    match = re.match(r"^([A-Za-z])--(.+)$", folder_name)
    if not match:
        return None
    drive = match.group(1).upper()
    rest = match.group(2)
    # Hyphens in Claude's encoding can represent path separators or literal hyphens;
    # prefer direct conversion and verify existence if possible.
    candidate = f"{drive}:\\" + rest.replace("-", "\\")
    if os.path.isdir(candidate):
        return os.path.normpath(candidate)
    # Try greedy existing prefix reconstruction
    parts = rest.split("-")
    cur = f"{drive}:\\"
    idx = 0
    while idx < len(parts):
        found_seg = None
        for end in range(len(parts), idx, -1):
            seg = "-".join(parts[idx:end])
            probe = os.path.join(cur, seg)
            if os.path.isdir(probe):
                found_seg = seg
                idx = end
                break
        if found_seg is None:
            return os.path.normpath(candidate)
        cur = os.path.join(cur, found_seg)
    return os.path.normpath(cur)


def _guard_allows(path: str, exclusions: tuple[str, ...] = ()) -> bool:
    """Return True if Guard permits deleting *path* without reparse/junction escape."""
    if _path_escapes_parent(path):
        return False
    try:
        canonical = os.path.realpath(os.path.abspath(path))
        g = Guard(roots=(canonical,), exclusions=exclusions)
        g.check(path)
        return True
    except (GuardError, ValueError, OSError):
        return False


# ---------------------------------------------------------------------------
# Payload Composition Profiler
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContentProfile:
    """Breakdown of what actually occupies bytes inside an artifact path."""

    total_bytes: int = 0
    logical_bytes: int = 0
    on_disk_bytes: int = 0
    files: int = 0
    dirs: int = 0
    generated_bytes: int = 0
    transcript_bytes: int = 0
    knowledge_bytes: int = 0
    binary_bytes: int = 0
    media_bytes: int = 0
    other_bytes: int = 0
    latest_mtime: float = 0.0
    oldest_mtime: float = 0.0
    truncated: bool = False

    @property
    def bloat_ratio(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return round((self.generated_bytes + self.media_bytes) / self.total_bytes, 4)

    @property
    def knowledge_ratio(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return round(self.knowledge_bytes / self.total_bytes, 4)

    @property
    def binary_ratio(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return round(self.binary_bytes / self.total_bytes, 4)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_bytes": self.total_bytes,
            "logical_bytes": self.logical_bytes,
            "on_disk_bytes": self.on_disk_bytes,
            "files": self.files,
            "dirs": self.dirs,
            "generated_bytes": self.generated_bytes,
            "transcript_bytes": self.transcript_bytes,
            "knowledge_bytes": self.knowledge_bytes,
            "binary_bytes": self.binary_bytes,
            "media_bytes": self.media_bytes,
            "other_bytes": self.other_bytes,
            "bloat_ratio": self.bloat_ratio,
            "knowledge_ratio": self.knowledge_ratio,
            "binary_ratio": self.binary_ratio,
            "truncated": self.truncated,
        }


def profile_path(
    target_path: str,
    *,
    force_generated: bool = False,
    measure_on_disk: bool = True,
    cancel: CancelToken | None = None,
    deadline: float | None = None,
    max_entries: int = MAX_WALK_ENTRIES,
) -> ContentProfile:
    """Profile file composition of a file or directory without following junctions."""
    if _is_reparse_path(target_path):
        return ContentProfile()
    try:
        root_st = os.stat(target_path, follow_symlinks=False)
    except OSError:
        return ContentProfile()
    root_attrs = getattr(root_st, "st_file_attributes", 0)
    if (root_attrs & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(root_st.st_mode):
        return ContentProfile()

    if not stat.S_ISDIR(root_st.st_mode):
        attrs = root_attrs
        logical = root_st.st_size
        on_disk = allocated_size(target_path, attrs, logical) if measure_on_disk else logical
        sz = on_disk if measure_on_disk else logical
        name_low = os.path.basename(target_path).lower()
        ext = Path(name_low).suffix
        gen = tr = know = bnr = med = oth = 0
        if force_generated or name_low == "events.jsonl" or ext in _GENERATED_EXTS:
            gen = sz
        elif ext in _BINARY_EXTS:
            bnr = sz
        elif name_low in _KNOWLEDGE_NAMES or ext in _KNOWLEDGE_EXTS:
            know = sz
        elif ext in _TRANSCRIPT_EXTS:
            tr = sz
        elif ext in _MEDIA_EXTS:
            med = sz
        else:
            oth = sz
        return ContentProfile(
            total_bytes=sz,
            logical_bytes=logical,
            on_disk_bytes=on_disk,
            files=1,
            dirs=0,
            generated_bytes=gen,
            transcript_bytes=tr,
            knowledge_bytes=know,
            binary_bytes=bnr,
            media_bytes=med,
            other_bytes=oth,
            latest_mtime=root_st.st_mtime,
            oldest_mtime=root_st.st_mtime,
        )

    total = logical_total = on_disk_total = files = dirs = 0
    gen = tr = know = bnr = med = oth = 0
    latest = 0.0
    oldest = 0.0
    truncated = False
    seen = 0

    root_leaf = os.path.basename(os.path.normpath(target_path)).lower()
    root_is_gen = force_generated or root_leaf in _GENERATED_DIRS
    stack: list[tuple[str, bool, bool]] = [(target_path, root_is_gen, False)]

    while stack:
        if cancel is not None and cancel.stopped:
            truncated = True
            break
        if deadline is not None and time.monotonic() >= deadline:
            truncated = True
            break
        cur, in_gen_dir, in_user_dir = stack.pop()
        try:
            scanner = os.scandir(cur)
        except OSError:
            continue
        with scanner:
            for entry in scanner:
                seen += 1
                if seen > max_entries:
                    truncated = True
                    break
                if cancel is not None and cancel.stopped:
                    truncated = True
                    break
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                attrs = getattr(st, "st_file_attributes", 0)
                if is_reparse(entry, attrs):
                    continue
                name_low = entry.name.lower()
                if stat.S_ISDIR(st.st_mode):
                    dirs += 1
                    child_gen = in_gen_dir or (name_low in _GENERATED_DIRS)
                    child_user = in_user_dir or (name_low in {".user_uploaded", "skills", "rules"})
                    stack.append((entry.path, child_gen, child_user))
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                files += 1
                logical = st.st_size
                alloc = allocated_size(entry.path, attrs, logical) if measure_on_disk else logical
                sz = alloc if measure_on_disk else logical
                total += sz
                logical_total += logical
                on_disk_total += alloc
                if st.st_mtime > latest:
                    latest = st.st_mtime
                if oldest == 0.0 or st.st_mtime < oldest:
                    oldest = st.st_mtime

                dot = name_low.rfind(".")
                ext = name_low[dot:] if dot > 0 else ""
                if in_user_dir:
                    know += sz
                elif in_gen_dir or name_low == "events.jsonl" or ext in _GENERATED_EXTS:
                    gen += sz
                elif ext in _BINARY_EXTS:
                    bnr += sz
                elif name_low in _KNOWLEDGE_NAMES or ext in _KNOWLEDGE_EXTS:
                    know += sz
                elif ext in _TRANSCRIPT_EXTS:
                    tr += sz
                elif ext in _MEDIA_EXTS:
                    med += sz
                else:
                    oth += sz

    if latest == 0.0:
        latest = root_st.st_mtime
    if oldest == 0.0:
        oldest = root_st.st_mtime

    return ContentProfile(
        total_bytes=total,
        logical_bytes=logical_total,
        on_disk_bytes=on_disk_total,
        files=files,
        dirs=dirs,
        generated_bytes=gen,
        transcript_bytes=tr,
        knowledge_bytes=know,
        binary_bytes=bnr,
        media_bytes=med,
        other_bytes=oth,
        latest_mtime=latest,
        oldest_mtime=oldest,
        truncated=truncated,
    )


# ---------------------------------------------------------------------------
# Finding Model & Multi-Signal Scorer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentArtifact:
    """One analyzed AI agent brain, session, log dump, or artifact unit."""

    node_id: str
    agent: str
    agent_label: str
    name: str
    path: str
    volume: str
    kind: str
    size: int
    logical_size: int
    files: int
    mtime: float
    age_hours: float
    profile: ContentProfile
    is_active: bool
    is_subagent: bool
    is_protected: bool
    workspace_path: str | None
    workspace_exists: bool | None
    session_id: str | None
    session_base_dir: str | None
    score: int
    recommendation: str  # "safe_clean" | "review" | "keep"
    default_delete_mode: str  # "hard" | "recycle"
    signals: tuple[str, ...]
    reason_vi: str
    reason_en: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "agent": self.agent,
            "agent_label": self.agent_label,
            "name": self.name,
            "path": self.path,
            "volume": self.volume,
            "kind": self.kind,
            "size": self.size,
            "logical_size": self.logical_size,
            "files": self.files,
            "mtime": self.mtime,
            "age_hours": round(self.age_hours, 1),
            "profile": self.profile.as_dict(),
            "is_active": self.is_active,
            "is_subagent": self.is_subagent,
            "is_protected": self.is_protected,
            "workspace_path": self.workspace_path,
            "workspace_exists": self.workspace_exists,
            "session_id": self.session_id,
            "score": self.score,
            "recommendation": self.recommendation,
            "default_delete_mode": self.default_delete_mode,
            "signals": list(self.signals),
            "reason_vi": self.reason_vi,
            "reason_en": self.reason_en,
        }


@dataclass
class AgentAnalysisResult:
    """Aggregated output of :func:`analyze_agent_artifacts`."""

    scope: str
    items: list[AgentArtifact] = field(default_factory=list)
    total_bytes: int = 0
    safe_reclaimable_bytes: int = 0
    review_bytes: int = 0
    active_count: int = 0
    safe_count: int = 0
    review_count: int = 0
    keep_count: int = 0
    by_agent: dict[str, dict[str, int]] = field(default_factory=dict)
    scanned_roots: list[str] = field(default_factory=list)
    truncated: bool = False
    elapsed_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "items": [item.as_dict() for item in self.items],
            "total_items": len(self.items),
            "total_bytes": self.total_bytes,
            "safe_reclaimable_bytes": self.safe_reclaimable_bytes,
            "review_bytes": self.review_bytes,
            "active_count": self.active_count,
            "safe_count": self.safe_count,
            "review_count": self.review_count,
            "keep_count": self.keep_count,
            "by_agent": self.by_agent,
            "scanned_roots": self.scanned_roots,
            "truncated": self.truncated,
            "elapsed_s": round(self.elapsed_s, 3),
        }


def _evaluate_artifact(
    *,
    agent: str,
    name: str,
    path: str,
    kind: str,
    profile: ContentProfile,
    now: float,
    is_active: bool = False,
    is_subagent: bool = False,
    workspace_path: str | None = None,
    workspace_exists: bool | None = None,
    session_id: str | None = None,
    session_base_dir: str | None = None,
    extra_signals: Sequence[str] = (),
    exclusions: tuple[str, ...] = (),
) -> AgentArtifact:
    """Apply the 7-signal rubric to produce score, tier, and bilingual explanation."""
    age_s = max(0.0, now - profile.latest_mtime) if profile.latest_mtime > 0 else 0.0
    age_hours = age_s / 3600.0
    signals: list[str] = list(extra_signals)
    vi_parts: list[str] = []
    en_parts: list[str] = []

    guard_ok = _guard_allows(path, exclusions=exclusions)
    is_protected = not guard_ok
    if is_protected:
        signals.append("guard_protected")

    if not is_active and age_s < ACTIVE_WRITE_WINDOW_S and profile.latest_mtime > 0:
        is_active = True
        signals.append("recent_write")
    elif is_active:
        signals.append("active_lock")

    bloat_pct = int(round(profile.bloat_ratio * 100))
    know_pct = int(round(profile.knowledge_ratio * 100))

    if workspace_exists is False:
        signals.append("orphaned_workspace")
    if is_subagent and not is_active:
        signals.append("subagent_finished")
    elif is_subagent and is_active:
        signals.append("subagent_active")
    if profile.bloat_ratio >= 0.75:
        signals.append("high_generated_bloat")
    if profile.knowledge_bytes >= 2048 and profile.knowledge_ratio >= 0.15:
        signals.append("contains_knowledge")
    if profile.binary_bytes > 0 and kind != "stale_binary":
        signals.append("contains_binary")
    if profile.total_bytes >= 20 * 1024 * 1024:
        signals.append("large_footprint")

    default_delete_mode = "recycle"
    score = 0
    recommendation = "keep"

    if is_active:
        score = 0
        recommendation = "keep"
        if "recent_write" in signals:
            vi_parts.append("Vừa ghi dữ liệu (<15 phút), giữ lại để không cắt phiên đang chạy.")
            en_parts.append("Written within 15 min; kept to avoid interrupting an active session.")
        else:
            vi_parts.append("Phiên agent đang hoạt động hoặc đang giữ khoá (.lock); cần giữ lại.")
            en_parts.append("Agent session is active or holding a lock; protected from cleanup.")
    elif is_protected:
        score = 0
        recommendation = "keep"
        vi_parts.append("Đường dẫn thuộc vùng bảo vệ Guard hoặc danh sách loại trừ.")
        en_parts.append("Path is inside a Guard-protected subtree or user exclusion list.")
    elif kind == "knowledge_store" or (
        kind not in ("generated_bloat", "temp_cache") and profile.knowledge_ratio >= 0.45
    ):
        score = 20
        recommendation = "keep"
        vi_parts.append(
            f"Chủ yếu là tài liệu/tri thức ({know_pct}% markdown/cấu hình); nên giữ lại."
        )
        en_parts.append(
            f"Mostly curated knowledge/docs ({know_pct}% markdown/config); recommended to keep."
        )
    elif kind in ("generated_bloat", "temp_cache"):
        score = 78
        if profile.bloat_ratio >= 0.85:
            score += 10
        elif profile.bloat_ratio >= 0.60:
            score += 5
        if profile.total_bytes >= 10 * 1024 * 1024:
            score += 6
        if age_hours >= 24.0:
            score += 4
        if workspace_exists is False:
            score += 2
        if profile.binary_bytes > 0:
            score = min(score, 65)
        score = min(100, score)
        recommendation = "safe_clean" if score >= 75 else "review"
        default_delete_mode = "hard" if recommendation == "safe_clean" else "recycle"

        if kind == "generated_bloat":
            vi_parts.append(
                f"{bloat_pct}% dữ liệu tự sinh (log/step/events) từ phiên đã dừng; "
                "dọn phần này vẫn giữ nguyên file .md/plan."
            )
            en_parts.append(
                f"{bloat_pct}% machine-generated output (logs/steps/events) from an idle "
                "session; cleaning preserves .md plans and user notes."
            )
        else:
            vi_parts.append("File tạm/cache/log của agent, tự tái tạo khi cần.")
            en_parts.append("Transient agent temp/cache/log files; safely regenerable.")
    elif kind == "stale_binary":
        score = 68 + (6 if age_hours >= 72.0 else 0)
        score = min(74, score)
        recommendation = "review"
        default_delete_mode = "recycle"
        vi_parts.append(
            "Bản binary runtime đời cũ đã có phiên bản mới hơn bên cạnh; kiểm tra trước khi xoá."
        )
        en_parts.append(
            "Superseded older runtime binary alongside a newer installed version; review first."
        )
    elif kind == "stale_archive":
        score = 52
        if age_hours >= 168.0:
            score += 12
        if profile.total_bytes >= 25 * 1024 * 1024:
            score += 6
        if profile.bloat_ratio >= 0.60:
            score += 4
        score = min(74, score)
        recommendation = "review"
        default_delete_mode = "recycle"
        vi_parts.append("Bản sao lưu / lịch sử cũ của agent; nên kiểm tra trước khi dọn.")
        en_parts.append("Archived agent snapshot or backup history; review before cleaning.")
    elif kind == "worktree":
        score = 50
        if workspace_exists is False:
            score += 18
        if age_hours >= 168.0:
            score += 6
        score = min(74, score)
        recommendation = "review"
        default_delete_mode = "recycle"
        vi_parts.append("Git worktree do agent tạo ra; kiểm tra không còn thay đổi chưa commit.")
        en_parts.append("Agent-created git worktree; verify no uncommitted edits before deleting.")
    elif kind == "subagent_session":
        score = 54
        if workspace_exists is False:
            score += 14
        if profile.bloat_ratio >= 0.75:
            score += 6
        if age_hours >= 72.0:
            score += 4
        score = min(74, score)
        recommendation = "review"
        default_delete_mode = "recycle"
        vi_parts.append("Phiên subagent đã kết thúc.")
        en_parts.append("Completed subagent session.")
    else:
        # session_transcript or generic brain dir
        score = 36
        if workspace_exists is False:
            score += 22
        if profile.bloat_ratio >= 0.75:
            score += 12
        if age_hours >= 336.0:
            score += 10
        elif age_hours >= 72.0:
            score += 4
        if profile.total_bytes >= 20 * 1024 * 1024:
            score += 6
        if profile.knowledge_bytes >= 4096 and profile.knowledge_ratio >= 0.10:
            score -= 14
        if profile.binary_bytes > 0:
            score -= 20
        score = max(10, min(72, score))
        recommendation = "review" if score >= 40 else "keep"
        default_delete_mode = "recycle"
        vi_parts.append(
            f"Phiên hội thoại/brain ({bloat_pct}% log tự sinh, {know_pct}% tài liệu)."
        )
        en_parts.append(
            f"Session transcript/brain ({bloat_pct}% generated bloat, {know_pct}% docs)."
        )

    if workspace_exists is False and not is_active and not is_protected:
        vi_parts.append("Workspace gốc không còn tồn tại (mồ côi).")
        en_parts.append("Linked workspace no longer exists (orphaned).")
    elif workspace_exists is True and workspace_path and not is_active and not is_protected:
        vi_parts.append(f"Thuộc workspace: {os.path.basename(workspace_path) or workspace_path}.")
        en_parts.append(f"Workspace: {os.path.basename(workspace_path) or workspace_path}.")

    return AgentArtifact(
        node_id=_node_id(),
        agent=agent,
        agent_label=AGENT_LABELS.get(agent, agent),
        name=name,
        path=os.path.abspath(path),
        volume=volume_letter(path),
        kind=kind,
        size=profile.total_bytes,
        logical_size=profile.logical_bytes,
        files=profile.files,
        mtime=profile.latest_mtime,
        age_hours=age_hours,
        profile=profile,
        is_active=is_active,
        is_subagent=is_subagent,
        is_protected=is_protected,
        workspace_path=workspace_path,
        workspace_exists=workspace_exists,
        session_id=session_id,
        session_base_dir=session_base_dir,
        score=score,
        recommendation=recommendation,
        default_delete_mode=default_delete_mode,
        signals=tuple(dict.fromkeys(signals)),
        reason_vi=" ".join(vi_parts),
        reason_en=" ".join(en_parts),
    )


# ---------------------------------------------------------------------------
# Track A: Known AI Agent Ecosystem Probes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _AgyMeta:
    title: str
    workspace_path: str | None
    running: bool
    killed: bool
    is_subagent: bool
    step_count: int


def _load_agy_metadata(base_dir: str) -> tuple[dict[str, _AgyMeta], set[str]]:
    """Read Antigravity presence locks and conversation_summaries.db (read-only)."""
    meta: dict[str, _AgyMeta] = {}
    locked_sids: set[str] = set()

    presence_dir = os.path.join(base_dir, "presence")
    if os.path.isdir(presence_dir):
        with contextlib.suppress(OSError), os.scandir(presence_dir) as it:
            for entry in it:
                if entry.name.endswith(".lock") and _is_lock_held(entry.path):
                    locked_sids.add(entry.name[:-5])

    db_path = os.path.join(base_dir, "conversation_summaries.db")
    if Path(db_path).is_file():
        try:
            with _open_sqlite_ro(db_path, timeout=1.5) as con:
                rows = con.execute(
                    "SELECT conversation_id, title, workspace_uris, status, "
                    "not_fully_idle, killed, parent_conversation_id, nesting_depth, step_count "
                    "FROM conversation_summaries"
                ).fetchall()
                for row in rows:
                    sid = str(row[0] or "")
                    if not sid:
                        continue
                    title = str(row[1] or "").strip()
                    ws = _decode_workspace_uri(str(row[2] or ""))
                    status = str(row[3] or "")
                    not_idle = bool(row[4])
                    killed = bool(row[5])
                    parent_id = str(row[6] or "").strip()
                    nesting = _safe_int(row[7], 0)
                    steps = _safe_int(row[8], 0)
                    is_running = (
                        not_idle or status == "CASCADE_RUN_STATUS_RUNNING" or sid in locked_sids
                    )
                    meta[sid] = _AgyMeta(
                        title=title,
                        workspace_path=ws,
                        running=is_running,
                        killed=killed,
                        is_subagent=bool(parent_id) or nesting > 0,
                        step_count=steps,
                    )
        except (sqlite3.Error, OSError, ValueError) as exc:
            _log.debug("Could not read Antigravity DB %s: %s", db_path, exc)
    return meta, locked_sids


def _collect_superseded_versions(
    versions_dir: str,
    *,
    agent: str,
    label_prefix: str,
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
) -> list[AgentArtifact]:
    """Emit older superseded semantic-versioned files/dirs while keeping the newest version."""
    out: list[AgentArtifact] = []
    if not _is_safe_dir(versions_dir):
        return out
    entries: list[tuple[tuple[int, ...], str, str, bool]] = []
    with contextlib.suppress(OSError), os.scandir(versions_dir) as it:
        for entry in it:
            if cancel is not None and cancel.stopped:
                break
            if _is_reparse_path(entry.path):
                continue
            m = _SEMVER_ENTRY_RE.match(entry.name)
            if not m:
                continue
            is_dir = entry.is_dir(follow_symlinks=False)
            if not (is_dir or entry.is_file(follow_symlinks=False)):
                continue
            entries.append((_parse_version(m.group(1)), entry.name, entry.path, is_dir))
    if len(entries) < 2:
        return out
    entries.sort(key=lambda item: item[0])
    # Always protect the highest semantic version; surface older versions as stale_binary.
    for _ver, name, path, is_dir in entries[:-1]:
        if cancel is not None and cancel.stopped:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        prof = profile_path(
            path,
            measure_on_disk=measure_on_disk,
            cancel=cancel,
            deadline=deadline,
        )
        if prof.total_bytes < min_size_bytes:
            continue
        is_live = _has_active_lock_inside(path) if is_dir else _is_lock_held(path)
        if prof.latest_mtime > 0 and (now - prof.latest_mtime) < ACTIVE_WRITE_WINDOW_S:
            is_live = True
        out.append(
            _evaluate_artifact(
                agent=agent,
                name=f"{label_prefix}: {name}",
                path=path,
                kind="stale_binary",
                profile=prof,
                now=now,
                is_active=is_live,
                extra_signals=("superseded_binary",),
                exclusions=exclusions,
            )
        )
    return out


def _collect_old_backup_binaries(
    bin_dir: str,
    *,
    agent: str,
    label_prefix: str,
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
) -> list[AgentArtifact]:
    """Emit unlocked ``*.exe.old`` / ``*.exe.<ts>.old`` updater backup files as pure bloat."""
    out: list[AgentArtifact] = []
    if not _is_safe_dir(bin_dir):
        return out
    with contextlib.suppress(OSError), os.scandir(bin_dir) as it:
        for entry in it:
            if cancel is not None and cancel.stopped:
                break
            if not entry.is_file(follow_symlinks=False) or _is_reparse_path(entry.path):
                continue
            if not _OLD_BACKUP_BIN_RE.match(entry.name):
                continue
            prof = profile_path(
                entry.path,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes < min_size_bytes:
                continue
            is_live = _is_lock_held(entry.path)
            if prof.latest_mtime > 0 and (now - prof.latest_mtime) < ACTIVE_WRITE_WINDOW_S:
                is_live = True
            out.append(
                _evaluate_artifact(
                    agent=agent,
                    name=f"{label_prefix}: {entry.name}",
                    path=entry.path,
                    kind="temp_cache",
                    profile=prof,
                    now=now,
                    is_active=is_live,
                    extra_signals=("pure_temp_cache", "superseded_binary"),
                    exclusions=exclusions,
                )
            )
    return out


def _probe_antigravity(
    home: str,
    *,
    local_app: str | Sequence[str] = (),
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
    extra_archive_roots: Sequence[str] = (),
) -> list[AgentArtifact]:
    out: list[AgentArtifact] = []
    for rel in (
        os.path.join(".gemini", "antigravity-cli"),
        os.path.join(".gemini", "antigravity-ide"),
    ):
        base = os.path.join(home, rel)
        if not os.path.isdir(base):
            continue
        meta_map, locked_sids = _load_agy_metadata(base)

        # 1. brain/<sid>: surgically inspect .system_generated first!
        brain_root = os.path.join(base, "brain")
        if _is_safe_dir(brain_root):
            with contextlib.suppress(OSError), os.scandir(brain_root) as it:
                for entry in it:
                    if cancel is not None and cancel.stopped:
                        break
                    if not entry.is_dir(follow_symlinks=False) or _is_reparse_path(entry.path):
                        continue
                    sid = entry.name
                    m = meta_map.get(sid)
                    is_active = (
                        (sid in locked_sids)
                        or (m.running if m else False)
                        or _has_active_lock_inside(entry.path)
                    )
                    ws_path = m.workspace_path if m else None
                    ws_exists = os.path.isdir(ws_path) if ws_path else None
                    label_title = (m.title[:64] if m and m.title else sid[:12])
                    is_sub = m.is_subagent if m else False

                    sg_dir = os.path.join(entry.path, ".system_generated")
                    if _is_safe_dir(sg_dir):
                        sg_prof = profile_path(
                            sg_dir,
                            force_generated=True,
                            measure_on_disk=measure_on_disk,
                            cancel=cancel,
                            deadline=deadline,
                        )
                        if sg_prof.total_bytes >= min_size_bytes:
                            out.append(
                                _evaluate_artifact(
                                    agent="antigravity",
                                    name=f"{label_title} (.system_generated)",
                                    path=sg_dir,
                                    kind="generated_bloat",
                                    profile=sg_prof,
                                    now=now,
                                    is_active=is_active or _has_active_lock_inside(sg_dir),
                                    is_subagent=is_sub,
                                    workspace_path=ws_path,
                                    workspace_exists=ws_exists,
                                    session_id=sid,
                                    session_base_dir=base,
                                    extra_signals=("knowledge_preserved",),
                                    exclusions=exclusions,
                                )
                            )
                            continue

                    prof = profile_path(
                        entry.path,
                        measure_on_disk=measure_on_disk,
                        cancel=cancel,
                        deadline=deadline,
                    )
                    if prof.total_bytes >= min_size_bytes:
                        out.append(
                            _evaluate_artifact(
                                agent="antigravity",
                                name=f"Brain: {label_title}",
                                path=entry.path,
                                kind="subagent_session" if is_sub else "session_transcript",
                                profile=prof,
                                now=now,
                                is_active=is_active,
                                is_subagent=is_sub,
                                workspace_path=ws_path,
                                workspace_exists=ws_exists,
                                session_id=sid,
                                session_base_dir=base,
                                exclusions=exclusions,
                            )
                        )

        # 2. conversations/<sid>.* (skip SQLite WAL/SHM sidecars so DB is never half-deleted)
        conv_root = os.path.join(base, "conversations")
        if _is_safe_dir(conv_root):
            with contextlib.suppress(OSError), os.scandir(conv_root) as it:
                for entry in it:
                    if cancel is not None and cancel.stopped:
                        break
                    if (
                        not entry.is_file(follow_symlinks=False)
                        or _is_reparse_path(entry.path)
                        or _is_sqlite_sidecar(entry.name)
                    ):
                        continue
                    stem = entry.name.split(".")[0]
                    m = meta_map.get(stem)
                    sidecar_locked = any(
                        _is_lock_held(entry.path + sfx) for sfx in ("-wal", "-shm")
                    )
                    is_active = (
                        (stem in locked_sids)
                        or (m.running if m else False)
                        or _is_lock_held(entry.path)
                        or sidecar_locked
                    )
                    ws_path = m.workspace_path if m else None
                    ws_exists = os.path.isdir(ws_path) if ws_path else None
                    is_sub = m.is_subagent if m else False
                    label_title = m.title[:64] if m and m.title else entry.name
                    prof = profile_path(
                        entry.path,
                        measure_on_disk=measure_on_disk,
                        cancel=cancel,
                        deadline=deadline,
                    )
                    if prof.total_bytes >= min_size_bytes:
                        out.append(
                            _evaluate_artifact(
                                agent="antigravity",
                                name=f"Session: {label_title}",
                                path=entry.path,
                                kind="subagent_session" if is_sub else "session_transcript",
                                profile=prof,
                                now=now,
                                is_active=is_active,
                                is_subagent=is_sub,
                                workspace_path=ws_path,
                                workspace_exists=ws_exists,
                                session_id=stem,
                                session_base_dir=base,
                                exclusions=exclusions,
                            )
                        )

        # 3. Pure transient subdirs: scratch, log, crashes, cache
        for leaf, label in (
            ("scratch", "Antigravity scratch"),
            ("log", "Antigravity logs"),
            ("crashes", "Antigravity crashes"),
            ("cache", "Antigravity cache"),
        ):
            sub = os.path.join(base, leaf)
            if not _is_safe_dir(sub):
                continue
            prof = profile_path(
                sub,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="antigravity",
                        name=label,
                        path=sub,
                        kind="temp_cache",
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(sub),
                        extra_signals=("pure_temp_cache",),
                        exclusions=exclusions,
                    )
                )

    # 4. ~/Antigravity-Archive/* (plus redirected OneDrive archive folders when present)
    archive_roots = [os.path.join(home, "Antigravity-Archive"), *extra_archive_roots]
    seen_arch: set[str] = set()
    for archive_root in archive_roots:
        if not archive_root or not _is_safe_dir(archive_root):
            continue
        norm_arch = os.path.normcase(os.path.realpath(archive_root))
        if norm_arch in seen_arch:
            continue
        seen_arch.add(norm_arch)
        with contextlib.suppress(OSError), os.scandir(archive_root) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False) or _is_reparse_path(entry.path):
                    continue
                prof = profile_path(
                    entry.path,
                    measure_on_disk=measure_on_disk,
                    cancel=cancel,
                    deadline=deadline,
                )
                if prof.total_bytes >= min_size_bytes:
                    out.append(
                        _evaluate_artifact(
                            agent="antigravity",
                            name=f"Archive: {entry.name}",
                            path=entry.path,
                            kind="stale_archive",
                            profile=prof,
                            now=now,
                            is_active=_has_active_lock_inside(entry.path),
                            extra_signals=("stale_archive",),
                            exclusions=exclusions,
                        )
                    )

    # 5. Superseded .exe*.old updater backups in LocalAppData\agy\bin & ~/.gemini/.../bin
    agy_bin_dirs = [os.path.join(home, ".gemini", "antigravity-cli", "bin")]
    for local_root in _as_dir_list(local_app):
        agy_bin_dirs.append(os.path.join(local_root, "agy", "bin"))
    for bdir in agy_bin_dirs:
        out.extend(
            _collect_old_backup_binaries(
                bdir,
                agent="antigravity",
                label_prefix="Old AGY updater backup",
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            )
        )
    return out


def _probe_codex(
    home: str,
    *,
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
) -> list[AgentArtifact]:
    out: list[AgentArtifact] = []
    base = os.path.join(home, ".codex")
    if not os.path.isdir(base):
        return out

    # Safe temp/cache subdirs (NEVER touch .sandbox-bin, skills, config)
    for leaf, kind, label in (
        (".tmp", "temp_cache", "Codex temp (.tmp)"),
        ("artifacts", "generated_bloat", "Codex artifacts"),
        ("backups", "stale_archive", "Codex backups"),
    ):
        sub = os.path.join(base, leaf)
        if not _is_safe_dir(sub):
            continue
        prof = profile_path(
            sub,
            force_generated=(kind in ("temp_cache", "generated_bloat")),
            measure_on_disk=measure_on_disk,
            cancel=cancel,
            deadline=deadline,
        )
        if prof.total_bytes >= min_size_bytes:
            out.append(
                _evaluate_artifact(
                    agent="codex",
                    name=label,
                    path=sub,
                    kind=kind,
                    profile=prof,
                    now=now,
                    is_active=_has_active_lock_inside(sub),
                    extra_signals=("pure_temp_cache",) if kind == "temp_cache" else (),
                    exclusions=exclusions,
                )
            )

    # Worktrees
    wt_root = os.path.join(base, "worktrees")
    if _is_safe_dir(wt_root):
        with contextlib.suppress(OSError), os.scandir(wt_root) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False) or _is_reparse_path(entry.path):
                    continue
                prof = profile_path(
                    entry.path,
                    measure_on_disk=measure_on_disk,
                    cancel=cancel,
                    deadline=deadline,
                )
                if prof.total_bytes >= min_size_bytes:
                    out.append(
                        _evaluate_artifact(
                            agent="codex",
                            name=f"Worktree: {entry.name}",
                            path=entry.path,
                            kind="worktree",
                            profile=prof,
                            now=now,
                            is_active=_has_active_lock_inside(entry.path),
                            exclusions=exclusions,
                        )
                    )

    # Sessions: walk to individual .jsonl files so we can extract workspace cwd & size
    sessions_root = os.path.join(base, "sessions")
    if _is_safe_dir(sessions_root):
        stack = [sessions_root]
        while stack:
            if cancel is not None and cancel.stopped:
                break
            cur = stack.pop()
            try:
                sc = os.scandir(cur)
            except OSError:
                continue
            with sc:
                for entry in sc:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_reparse(entry, getattr(st, "st_file_attributes", 0)):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(st.st_mode) and entry.name.lower().endswith(".jsonl"):
                        if st.st_size < min_size_bytes:
                            continue
                        prof = profile_path(
                            entry.path,
                            measure_on_disk=measure_on_disk,
                            cancel=cancel,
                            deadline=deadline,
                        )
                        ws_path = _extract_cwd_from_jsonl(entry.path)
                        ws_exists = os.path.isdir(ws_path) if ws_path else None
                        out.append(
                            _evaluate_artifact(
                                agent="codex",
                                name=f"Session: {entry.name}",
                                path=entry.path,
                                kind="session_transcript",
                                profile=prof,
                                now=now,
                                is_active=(
                                    _is_lock_held(entry.path)
                                    or _is_lock_held(entry.path + ".lock")
                                ),
                                workspace_path=ws_path,
                                workspace_exists=ws_exists,
                                exclusions=exclusions,
                            )
                        )

    # Top-level sandbox*.log and unlocked logs_*.sqlite log DBs
    with contextlib.suppress(OSError), os.scandir(base) as it:
        for entry in it:
            if not entry.is_file(follow_symlinks=False) or _is_reparse_path(entry.path):
                continue
            low_name = entry.name.lower()
            is_sandbox_log = low_name.endswith(".log") and low_name.startswith("sandbox")
            is_log_db = low_name.startswith("logs_") and low_name.endswith(".sqlite")
            if not (is_sandbox_log or is_log_db):
                continue
            prof = profile_path(
                entry.path,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                locked_now = _is_lock_held(entry.path)
                if is_log_db:
                    locked_now = locked_now or any(
                        _is_lock_held(entry.path + sfx) for sfx in ("-wal", "-shm")
                    )
                    if prof.latest_mtime > 0 and (now - prof.latest_mtime) < ACTIVE_WRITE_WINDOW_S:
                        locked_now = True
                out.append(
                    _evaluate_artifact(
                        agent="codex",
                        name=f"Log: {entry.name}",
                        path=entry.path,
                        kind="temp_cache",
                        profile=prof,
                        now=now,
                        is_active=locked_now,
                        extra_signals=("pure_temp_cache",),
                        exclusions=exclusions,
                    )
                )
    return out


def _as_dir_list(val: str | Sequence[str]) -> list[str]:
    raw = [val] if isinstance(val, str) else list(val)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not item:
            continue
        norm = os.path.normcase(os.path.abspath(item))
        if norm not in seen:
            seen.add(norm)
            out.append(item)
    return out


def _probe_copilot(
    home: str,
    local_app: str | Sequence[str],
    *,
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
) -> list[AgentArtifact]:
    out: list[AgentArtifact] = []
    base = os.path.join(home, ".copilot")
    if _is_safe_dir(base):
        ss_root = os.path.join(base, "session-state")
        if _is_safe_dir(ss_root):
            with contextlib.suppress(OSError), os.scandir(ss_root) as it:
                for entry in it:
                    if cancel is not None and cancel.stopped:
                        break
                    if not entry.is_dir(follow_symlinks=False) or _is_reparse_path(entry.path):
                        continue
                    ws_path = _read_workspace_yaml(os.path.join(entry.path, "workspace.yaml"))
                    ws_exists = os.path.isdir(ws_path) if ws_path else None
                    is_active = _has_active_lock_inside(entry.path)
                    short_ws = os.path.basename(ws_path) if ws_path else entry.name[:12]

                    emitted_surgical = False
                    # Surgical bloat items inside session-state/<uuid>:
                    # events.jsonl, rewind-file-snapshots, checkpoints
                    for leaf, suffix in (
                        ("events.jsonl", "events.jsonl"),
                        ("rewind-file-snapshots", "rewind snapshots"),
                        ("checkpoints", "checkpoints"),
                    ):
                        child = os.path.join(entry.path, leaf)
                        if not os.path.exists(child) or _is_reparse_path(child):
                            continue
                        cprof = profile_path(
                            child,
                            force_generated=True,
                            measure_on_disk=measure_on_disk,
                            cancel=cancel,
                            deadline=deadline,
                        )
                        if cprof.total_bytes >= min_size_bytes:
                            emitted_surgical = True
                            child_active = is_active or (
                                _has_active_lock_inside(child)
                                if os.path.isdir(child)
                                else _is_lock_held(child)
                            )
                            out.append(
                                _evaluate_artifact(
                                    agent="copilot",
                                    name=f"{short_ws} ({suffix})",
                                    path=child,
                                    kind="generated_bloat",
                                    profile=cprof,
                                    now=now,
                                    is_active=child_active,
                                    workspace_path=ws_path,
                                    workspace_exists=ws_exists,
                                    session_id=entry.name,
                                    session_base_dir=entry.path,
                                    extra_signals=("knowledge_preserved",),
                                    exclusions=exclusions,
                                )
                            )

                    if not emitted_surgical:
                        prof = profile_path(
                            entry.path,
                            measure_on_disk=measure_on_disk,
                            cancel=cancel,
                            deadline=deadline,
                        )
                        if prof.total_bytes >= min_size_bytes:
                            out.append(
                                _evaluate_artifact(
                                    agent="copilot",
                                    name=f"Copilot session: {short_ws}",
                                    path=entry.path,
                                    kind="session_transcript",
                                    profile=prof,
                                    now=now,
                                    is_active=is_active,
                                    workspace_path=ws_path,
                                    workspace_exists=ws_exists,
                                    session_id=entry.name,
                                    session_base_dir=entry.path,
                                    exclusions=exclusions,
                                )
                            )

        logs_dir = os.path.join(base, "logs")
        if _is_safe_dir(logs_dir):
            prof = profile_path(
                logs_dir,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="copilot",
                        name="Copilot CLI logs",
                        path=logs_dir,
                        kind="temp_cache",
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(logs_dir),
                        extra_signals=("pure_temp_cache",),
                        exclusions=exclusions,
                    )
                )

    for local_root in _as_dir_list(local_app):
        pkg_dir = os.path.join(local_root, "copilot", "pkg")
        if _is_safe_dir(pkg_dir):
            prof = profile_path(
                pkg_dir,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="copilot",
                        name="Copilot CLI pkg cache",
                        path=pkg_dir,
                        kind="temp_cache",
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(pkg_dir),
                        extra_signals=("pure_temp_cache",),
                        exclusions=exclusions,
                    )
                )
    return out


def _probe_claude(
    home: str,
    *,
    local_app: str | Sequence[str] = (),
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
) -> list[AgentArtifact]:
    out: list[AgentArtifact] = []
    # Superseded Claude Code binaries in ~/.local/share/claude/versions (& local_app)
    claude_ver_dirs = [os.path.join(home, ".local", "share", "claude", "versions")]
    for local_root in _as_dir_list(local_app):
        claude_ver_dirs.append(os.path.join(local_root, "claude", "versions"))
    seen_ver_dirs: set[str] = set()
    for vdir in claude_ver_dirs:
        if not _is_safe_dir(vdir):
            continue
        nv = os.path.normcase(os.path.realpath(vdir))
        if nv in seen_ver_dirs:
            continue
        seen_ver_dirs.add(nv)
        out.extend(
            _collect_superseded_versions(
                vdir,
                agent="claude",
                label_prefix="Old Claude binary",
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            )
        )

    base = os.path.join(home, ".claude")
    if not os.path.isdir(base):
        return out

    # Per-project transcript dirs (check decoded workspace existence!)
    proj_root = os.path.join(base, "projects")
    if _is_safe_dir(proj_root):
        with contextlib.suppress(OSError), os.scandir(proj_root) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False) or _is_reparse_path(entry.path):
                    continue
                prof = profile_path(
                    entry.path,
                    measure_on_disk=measure_on_disk,
                    cancel=cancel,
                    deadline=deadline,
                )
                if prof.total_bytes < min_size_bytes:
                    continue
                # Prefer exact cwd recorded inside .jsonl transcripts (accurate for
                # OneDrive / space / Unicode / POSIX paths), falling back to folder-name decode.
                ws_path: str | None = None
                with contextlib.suppress(OSError), os.scandir(entry.path) as pit:
                    for pe in pit:
                        if (
                            pe.name.endswith(".jsonl")
                            and pe.is_file(follow_symlinks=False)
                            and not _is_reparse_path(pe.path)
                        ):
                            ws_path = _extract_cwd_from_jsonl(pe.path)
                            if ws_path:
                                break
                if ws_path is None:
                    ws_path = _decode_claude_project_dir_name(entry.name)
                ws_exists = os.path.isdir(ws_path) if ws_path else None
                out.append(
                    _evaluate_artifact(
                        agent="claude",
                        name=f"Project: {os.path.basename(ws_path) if ws_path else entry.name}",
                        path=entry.path,
                        kind="session_transcript",
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(entry.path),
                        workspace_path=ws_path,
                        workspace_exists=ws_exists,
                        exclusions=exclusions,
                    )
                )

    # Pure transient/cache & archive subdirs (NEVER touch skills, agents, rules, plugins, settings)
    for leaf, kind, label in (
        ("cache", "temp_cache", "Claude cache"),
        ("paste-cache", "temp_cache", "Claude paste-cache"),
        ("shell-snapshots", "temp_cache", "Claude shell-snapshots"),
        ("downloads", "temp_cache", "Claude downloads"),
        ("file-history", "stale_archive", "Claude file-history"),
        ("backups", "stale_archive", "Claude backups"),
        ("transcripts", "session_transcript", "Claude transcripts"),
    ):
        sub = os.path.join(base, leaf)
        if not _is_safe_dir(sub):
            continue
        prof = profile_path(
            sub,
            force_generated=(kind == "temp_cache"),
            measure_on_disk=measure_on_disk,
            cancel=cancel,
            deadline=deadline,
        )
        if prof.total_bytes >= min_size_bytes:
            out.append(
                _evaluate_artifact(
                    agent="claude",
                    name=label,
                    path=sub,
                    kind=kind,
                    profile=prof,
                    now=now,
                    is_active=_has_active_lock_inside(sub),
                    extra_signals=("pure_temp_cache",) if kind == "temp_cache" else (),
                    exclusions=exclusions,
                )
            )
    return out


def _probe_kiro_qoder_orca_others(
    home: str,
    local_app: str | Sequence[str],
    roaming_app: str | Sequence[str],
    *,
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
) -> list[AgentArtifact]:
    out: list[AgentArtifact] = []
    local_roots = _as_dir_list(local_app)
    roaming_roots = _as_dir_list(roaming_app)

    # Kiro CLI: ~/.kiro/sessions + %LOCALAPPDATA%\Kiro-Cli\kas + stale versioned run/*.exe
    kiro_sessions = os.path.join(home, ".kiro", "sessions")
    if _is_safe_dir(kiro_sessions):
        prof = profile_path(
            kiro_sessions, measure_on_disk=measure_on_disk, cancel=cancel, deadline=deadline
        )
        if prof.total_bytes >= min_size_bytes:
            out.append(
                _evaluate_artifact(
                    agent="kiro",
                    name="Kiro sessions",
                    path=kiro_sessions,
                    kind="session_transcript",
                    profile=prof,
                    now=now,
                    is_active=_has_active_lock_inside(kiro_sessions),
                    exclusions=exclusions,
                )
            )

    for local_root in local_roots:
        kiro_kas = os.path.join(local_root, "Kiro-Cli", "kas")
        if _is_safe_dir(kiro_kas):
            prof = profile_path(
                kiro_kas,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="kiro",
                        name="Kiro semantic cache (kas)",
                        path=kiro_kas,
                        kind="temp_cache",
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(kiro_kas),
                        extra_signals=("pure_temp_cache",),
                        exclusions=exclusions,
                    )
                )

        # Detect superseded older versioned binaries inside Kiro-Cli/run (e.g. chat-cli-2.37.1.exe)
        kiro_run = os.path.join(local_root, "Kiro-Cli", "run")
        if _is_safe_dir(kiro_run):
            groups: dict[str, list[tuple[tuple[int, ...], str, str]]] = {}
            with contextlib.suppress(OSError), os.scandir(kiro_run) as it:
                for entry in it:
                    if not entry.is_file(follow_symlinks=False) or _is_reparse_path(entry.path):
                        continue
                    m = _VERSIONED_EXE_RE.match(entry.name)
                    if m:
                        prefix, ver_str = m.group(1).lower(), m.group(2)
                        groups.setdefault(prefix, []).append(
                            (_parse_version(ver_str), entry.name, entry.path)
                        )
            for _prefix, versions in groups.items():
                if len(versions) < 2:
                    continue
                versions.sort(key=lambda item: item[0])
                # Everything except the newest version is superseded!
                for _ver, fname, fpath in versions[:-1]:
                    prof = profile_path(
                        fpath,
                        measure_on_disk=measure_on_disk,
                        cancel=cancel,
                        deadline=deadline,
                    )
                    if prof.total_bytes >= min_size_bytes:
                        out.append(
                            _evaluate_artifact(
                                agent="kiro",
                                name=f"Old Kiro binary: {fname}",
                                path=fpath,
                                kind="stale_binary",
                                profile=prof,
                                now=now,
                                is_active=_is_lock_held(fpath),
                                extra_signals=("superseded_binary",),
                                exclusions=exclusions,
                            )
                        )

        # Devin CLI: superseded _versions + .old binaries + logs
        out.extend(
            _collect_superseded_versions(
                os.path.join(local_root, "devin", "cli", "_versions"),
                agent="devin",
                label_prefix="Old Devin CLI version",
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            )
        )
        out.extend(
            _collect_old_backup_binaries(
                os.path.join(local_root, "devin", "cli", "bin"),
                agent="devin",
                label_prefix="Old Devin backup",
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            )
        )
        out.extend(
            _collect_old_backup_binaries(
                os.path.join(local_root, "Kiro-Cli"),
                agent="kiro",
                label_prefix="Old Kiro backup",
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            )
        )

        # Zed external ACP agent npx cache
        zed_npx = os.path.join(local_root, "Zed", "external_agents", "registry", "npx")
        if _is_safe_dir(zed_npx):
            prof = profile_path(
                zed_npx,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="zed_ai",
                        name="Zed external agents cache (npx)",
                        path=zed_npx,
                        kind="temp_cache",
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(zed_npx),
                        extra_signals=("pure_temp_cache",),
                        exclusions=exclusions,
                    )
                )

        # Orca caches & profiles
        for rel, kind, label in (
            (os.path.join("orca-updater", "pending"), "temp_cache", "Orca updater pending"),
            (os.path.join("Orca", "daemon-host"), "temp_cache", "Orca daemon-host cache"),
            (
                os.path.join("Orca", "daemon-host-profiles"),
                "stale_archive",
                "Orca daemon-host profiles",
            ),
        ):
            sub = os.path.join(local_root, rel)
            if not _is_safe_dir(sub):
                continue
            prof = profile_path(
                sub,
                force_generated=(kind == "temp_cache"),
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="orca",
                        name=label,
                        path=sub,
                        kind=kind,
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(sub),
                        extra_signals=("pure_temp_cache",) if kind == "temp_cache" else (),
                        exclusions=exclusions,
                    )
                )

    # Qoder (NEVER touch ~/.qoder/bin!)
    qoder_base = os.path.join(home, ".qoder")
    if _is_safe_dir(qoder_base):
        for leaf, kind, label in (
            ("logs", "temp_cache", "Qoder logs"),
            ("tmp", "temp_cache", "Qoder tmp"),
            ("file-history", "stale_archive", "Qoder file-history"),
            ("projects", "session_transcript", "Qoder projects"),
        ):
            sub = os.path.join(qoder_base, leaf)
            if not _is_safe_dir(sub):
                continue
            prof = profile_path(
                sub,
                force_generated=(kind == "temp_cache"),
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="qoder",
                        name=label,
                        path=sub,
                        kind=kind,
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(sub),
                        extra_signals=("pure_temp_cache",) if kind == "temp_cache" else (),
                        exclusions=exclusions,
                    )
                )

    # Shared ~/.agents temp/artifacts/worktrees (NEVER touch skills, policies, AGENT_RULES.md)
    agents_base = os.path.join(home, ".agents")
    if _is_safe_dir(agents_base):
        for leaf, kind, label in (
            ("tmp", "temp_cache", "Shared agents tmp"),
            ("artifacts", "generated_bloat", "Shared agents artifacts"),
            ("worktrees", "worktree", "Shared agents worktrees"),
        ):
            sub = os.path.join(agents_base, leaf)
            if not _is_safe_dir(sub):
                continue
            prof = profile_path(
                sub,
                force_generated=(kind in ("temp_cache", "generated_bloat")),
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="mcp",
                        name=label,
                        path=sub,
                        kind=kind,
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(sub),
                        extra_signals=("pure_temp_cache",) if kind == "temp_cache" else (),
                        exclusions=exclusions,
                    )
                )

    # Grok CLI: updater downloads, cache, logs & bin/*.exe.old (never touch live exe)
    grok_base = os.path.join(home, ".grok")
    if _is_safe_dir(grok_base):
        for leaf, label in (
            ("downloads", "Grok CLI updater downloads"),
            ("marketplace-cache", "Grok CLI marketplace cache"),
            ("logs", "Grok CLI logs"),
        ):
            sub = os.path.join(grok_base, leaf)
            if not _is_safe_dir(sub):
                continue
            prof = profile_path(
                sub,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="grok",
                        name=label,
                        path=sub,
                        kind="temp_cache",
                        profile=prof,
                        now=now,
                        is_active=_has_active_lock_inside(sub),
                        extra_signals=("pure_temp_cache",),
                        exclusions=exclusions,
                    )
                )
        out.extend(
            _collect_old_backup_binaries(
                os.path.join(grok_base, "bin"),
                agent="grok",
                label_prefix="Old Grok backup",
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            )
        )

    # Headroom proxy logs & 9Router stale SQLite backups (NEVER touch active data.sqlite)
    headroom_logs = os.path.join(home, ".headroom", "logs")
    if _is_safe_dir(headroom_logs):
        prof = profile_path(
            headroom_logs,
            force_generated=True,
            measure_on_disk=measure_on_disk,
            cancel=cancel,
            deadline=deadline,
        )
        if prof.total_bytes >= min_size_bytes:
            out.append(
                _evaluate_artifact(
                    agent="headroom",
                    name="Headroom proxy logs",
                    path=headroom_logs,
                    kind="temp_cache",
                    profile=prof,
                    now=now,
                    is_active=_has_active_lock_inside(headroom_logs),
                    extra_signals=("pure_temp_cache",),
                    exclusions=exclusions,
                )
            )

    for roaming_root in roaming_roots:
        r9_db = os.path.join(roaming_root, "9router", "db")
        if _is_safe_dir(r9_db):
            r9_baks = os.path.join(r9_db, "backups")
            if _is_safe_dir(r9_baks):
                prof = profile_path(
                    r9_baks,
                    force_generated=True,
                    measure_on_disk=measure_on_disk,
                    cancel=cancel,
                    deadline=deadline,
                )
                if prof.total_bytes >= min_size_bytes:
                    out.append(
                        _evaluate_artifact(
                            agent="router9",
                            name="9Router DB backups",
                            path=r9_baks,
                            kind="temp_cache",
                            profile=prof,
                            now=now,
                            is_active=_has_active_lock_inside(r9_baks),
                            extra_signals=("pure_temp_cache",),
                            exclusions=exclusions,
                        )
                    )
            with contextlib.suppress(OSError), os.scandir(r9_db) as it:
                for entry in it:
                    if not entry.is_file(follow_symlinks=False) or _is_reparse_path(entry.path):
                        continue
                    if ".bak" not in entry.name.lower():
                        continue
                    prof = profile_path(
                        entry.path,
                        force_generated=True,
                        measure_on_disk=measure_on_disk,
                        cancel=cancel,
                        deadline=deadline,
                    )
                    if prof.total_bytes >= min_size_bytes:
                        out.append(
                            _evaluate_artifact(
                                agent="router9",
                                name=f"9Router DB backup: {entry.name}",
                                path=entry.path,
                                kind="temp_cache",
                                profile=prof,
                                now=now,
                                is_active=_is_lock_held(entry.path),
                                extra_signals=("pure_temp_cache",),
                                exclusions=exclusions,
                            )
                        )

    # Other AI IDEs & MCP browser/desktop caches
    extra_targets: list[tuple[str, str, str, str]] = [
        ("mcp", os.path.join(home, ".playwright-mcp"), "temp_cache", "Playwright MCP cache"),
        ("mcp", os.path.join(home, ".agent-browser"), "temp_cache", "Agent browser cache"),
        ("mcp", os.path.join(home, ".agent-desktop"), "temp_cache", "Agent desktop cache"),
        (
            "mcp",
            os.path.join(home, ".cache", "chrome-devtools-mcp"),
            "temp_cache",
            "Chrome DevTools MCP cache",
        ),
        ("mcp", os.path.join(home, ".opencode", "logs"), "temp_cache", "OpenCode logs"),
    ]
    for roaming_root in roaming_roots:
        extra_targets.extend(
            [
                (
                    "orca",
                    os.path.join(roaming_root, "orca", "logs"),
                    "temp_cache",
                    "Orca desktop logs",
                ),
                (
                    "cursor",
                    os.path.join(roaming_root, "Cursor", "logs"),
                    "temp_cache",
                    "Cursor logs",
                ),
                (
                    "cursor",
                    os.path.join(roaming_root, "Cursor", "Cache"),
                    "temp_cache",
                    "Cursor HTTP cache",
                ),
                (
                    "cursor",
                    os.path.join(roaming_root, "Cursor", "CachedData"),
                    "temp_cache",
                    "Cursor CachedData",
                ),
                (
                    "windsurf",
                    os.path.join(roaming_root, "Windsurf", "logs"),
                    "temp_cache",
                    "Windsurf logs",
                ),
                (
                    "cline",
                    os.path.join(
                        roaming_root,
                        "Code",
                        "User",
                        "globalStorage",
                        "saoudrizwan.claude-dev",
                        "tasks",
                    ),
                    "session_transcript",
                    "Cline task history",
                ),
                (
                    "cline",
                    os.path.join(
                        roaming_root,
                        "Code",
                        "User",
                        "globalStorage",
                        "rooveterinaryinc.roo-cline",
                        "tasks",
                    ),
                    "session_transcript",
                    "Roo Code task history",
                ),
                (
                    "vscode_ai",
                    os.path.join(
                        roaming_root, "Code", "User", "globalStorage", "github.copilot-chat"
                    ),
                    "session_transcript",
                    "VS Code Copilot Chat storage",
                ),
            ]
        )

    for agent_id, path, kind, label in extra_targets:
        if not _is_safe_dir(path):
            continue
        prof = profile_path(
            path,
            force_generated=(kind == "temp_cache"),
            measure_on_disk=measure_on_disk,
            cancel=cancel,
            deadline=deadline,
        )
        if prof.total_bytes >= min_size_bytes:
            out.append(
                _evaluate_artifact(
                    agent=agent_id,
                    name=label,
                    path=path,
                    kind=kind,
                    profile=prof,
                    now=now,
                    is_active=_has_active_lock_inside(path),
                    extra_signals=("pure_temp_cache",) if kind == "temp_cache" else (),
                    exclusions=exclusions,
                )
            )
    return out


# ---------------------------------------------------------------------------
# Track B: Structural & Content Heuristic Discovery for Unknown Brain Dirs
# ---------------------------------------------------------------------------


_MAX_BRAIN_SG_DEPTH: Final = 3


def _has_recent_direct_file_write(folder: str, now: float) -> bool:
    """Return True if any direct regular file in *folder* was modified recently."""
    if not _is_safe_dir(folder):
        return False
    try:
        with os.scandir(folder) as it:
            for idx, entry in enumerate(it):
                if idx >= 200:
                    break
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_reparse(entry, getattr(st, "st_file_attributes", 0)):
                    continue
                if (
                    stat.S_ISREG(st.st_mode)
                    and st.st_mtime > 0
                    and (now - st.st_mtime) < ACTIVE_WRITE_WINDOW_S
                ):
                    return True
    except OSError:
        return False
    return False


def _find_nested_system_generated(
    root_dir: str,
    prefix_label: str,
    *,
    max_depth: int = _MAX_BRAIN_SG_DEPTH,
    cancel: CancelToken | None,
    deadline: float | None,
) -> tuple[list[tuple[str, str, str]], bool]:
    """Iteratively find safe ``.system_generated`` subdirs inside *root_dir*."""
    found: list[tuple[str, str, str]] = []
    truncated = False
    if not _is_safe_dir(root_dir):
        return found, truncated

    stack: list[tuple[str, str, int]] = [(root_dir, prefix_label, 0)]
    while stack:
        if cancel is not None and cancel.stopped:
            return found, True
        if deadline is not None and time.monotonic() >= deadline:
            return found, True
        cur_dir, cur_label, depth = stack.pop()
        try:
            scanner = os.scandir(cur_dir)
        except OSError:
            continue
        with scanner:
            for entry in scanner:
                if cancel is not None and cancel.stopped:
                    return found, True
                if deadline is not None and time.monotonic() >= deadline:
                    return found, True
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_reparse(entry, getattr(st, "st_file_attributes", 0)):
                    continue
                if not stat.S_ISDIR(st.st_mode):
                    continue
                low = entry.name.lower()
                if low == ".system_generated":
                    if _is_safe_dir(entry.path):
                        found.append((entry.path, f"{cur_label}/{entry.name}", cur_dir))
                    continue
                if low in _HEURISTIC_SKIP_DIRS:
                    continue
                if depth < max_depth and _is_safe_dir(entry.path):
                    stack.append((entry.path, f"{cur_label}/{entry.name}", depth + 1))
    return found, truncated


def _dir_looks_like_agent_brain(folder: str) -> tuple[bool, str]:
    """Structural proof that an arbitrary folder is an AI agent brain/artifact dir."""
    name_low = os.path.basename(os.path.normpath(folder)).lower()
    if name_low == ".system_generated":
        return True, "generated_bloat"

    uuid_dirs = 0
    has_sys_gen = False
    has_ai_jsonl = False
    has_scratch_or_tmp = False
    has_brain_subdir = False

    try:
        with os.scandir(folder) as it:
            for idx, entry in enumerate(it):
                if idx >= 200:
                    break
                el = entry.name.lower()
                if entry.is_dir(follow_symlinks=False):
                    if el == ".system_generated":
                        has_sys_gen = True
                    elif el == "brain":
                        has_brain_subdir = True
                    elif el in ("tmp", "scratch", "logs", "crashes", "cache"):
                        has_scratch_or_tmp = True
                    elif _UUID_RE.match(entry.name):
                        uuid_dirs += 1
                elif entry.is_file(follow_symlinks=False) and (
                    el == "events.jsonl"
                    or (el.endswith(".jsonl") and _looks_like_ai_jsonl(entry.path))
                ):
                    has_ai_jsonl = True
    except OSError:
        return False, ""

    if has_sys_gen:
        return True, "session_transcript"
    if uuid_dirs >= 1 and (name_low in _HEURISTIC_BRAIN_NAMES or has_ai_jsonl):
        return True, "session_transcript"
    if has_ai_jsonl:
        return True, "session_transcript"
    if name_low in (".agy", ".antigravity") and (has_brain_subdir or has_scratch_or_tmp):
        return True, "knowledge_store"
    return False, ""


def _probe_workspace_agy_dir(
    agy_dir: str,
    workspace_dir: str,
    already_seen: set[str],
    *,
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
) -> tuple[list[AgentArtifact], bool]:
    """Surgically split transient caches & .system_generated bloat inside .agy/.antigravity.

    Preserves curated markdown/docs inside ``.agy/brain/`` and ``.agy/brain/<session>/``
    while still surfacing ``tmp``, ``scratch``, ``logs``, ``crashes``, ``cache``,
    ``.agy/.system_generated``, ``.agy/brain/.system_generated``, and nested
    ``.agy/brain/.../.system_generated``.
    """
    out: list[AgentArtifact] = []
    truncated = False
    agy_name = os.path.basename(os.path.normpath(agy_dir))
    parent_proj = os.path.basename(os.path.normpath(workspace_dir)) or workspace_dir

    for sub_leaf in ("tmp", "scratch", "logs", "crashes", "cache"):
        if cancel is not None and cancel.stopped:
            return out, True
        if deadline is not None and time.monotonic() >= deadline:
            return out, True
        sub_p = os.path.join(agy_dir, sub_leaf)
        if not _is_safe_dir(sub_p):
            continue
        norm_sub = os.path.normcase(os.path.realpath(sub_p))
        if norm_sub in already_seen:
            continue
        sprof = profile_path(
            sub_p,
            force_generated=True,
            measure_on_disk=measure_on_disk,
            cancel=cancel,
            deadline=deadline,
        )
        if sprof.total_bytes >= min_size_bytes:
            out.append(
                _evaluate_artifact(
                    agent="generic_agent",
                    name=f"{parent_proj}/{agy_name}/{sub_leaf}",
                    path=sub_p,
                    kind="temp_cache",
                    profile=sprof,
                    now=now,
                    is_active=_has_active_lock_inside(sub_p),
                    workspace_path=workspace_dir,
                    workspace_exists=True,
                    extra_signals=("heuristic_brain", "pure_temp_cache"),
                    exclusions=exclusions,
                )
            )

    # Collect surgical .system_generated targets: (sg_path, display_name, session_base_dir)
    sg_candidates: list[tuple[str, str, str]] = []
    direct_sg = os.path.join(agy_dir, ".system_generated")
    if _is_safe_dir(direct_sg):
        sg_candidates.append(
            (direct_sg, f"{parent_proj}/{agy_name}/.system_generated", agy_dir)
        )

    brain_sub = os.path.join(agy_dir, "brain")
    if _is_safe_dir(brain_sub):
        nested_sg, nested_trunc = _find_nested_system_generated(
            brain_sub,
            f"{parent_proj}/{agy_name}/brain",
            cancel=cancel,
            deadline=deadline,
        )
        sg_candidates.extend(nested_sg)
        truncated = truncated or nested_trunc

    norm_agy = os.path.normcase(os.path.realpath(agy_dir))
    norm_brain = (
        os.path.normcase(os.path.realpath(brain_sub)) if _is_safe_dir(brain_sub) else ""
    )
    agy_locked = _has_active_lock_inside(agy_dir)
    brain_locked = _has_active_lock_inside(brain_sub) if norm_brain else False
    seen_sg: set[str] = set()
    for sg_path, sg_name, base_container in sg_candidates:
        if cancel is not None and cancel.stopped:
            truncated = True
            break
        if deadline is not None and time.monotonic() >= deadline:
            truncated = True
            break
        norm_sg = os.path.normcase(os.path.realpath(sg_path))
        if norm_sg in already_seen or norm_sg in seen_sg:
            continue
        seen_sg.add(norm_sg)
        sg_prof = profile_path(
            sg_path,
            force_generated=True,
            measure_on_disk=measure_on_disk,
            cancel=cancel,
            deadline=deadline,
        )
        if sg_prof.total_bytes >= min_size_bytes:
            norm_base = os.path.normcase(os.path.realpath(base_container))
            is_session_container = norm_base not in (norm_agy, norm_brain)
            is_live = (
                agy_locked
                or brain_locked
                or _has_active_lock_inside(base_container)
                or _has_active_lock_inside(sg_path)
                or (is_session_container and _has_recent_direct_file_write(base_container, now))
            )
            out.append(
                _evaluate_artifact(
                    agent="generic_agent",
                    name=sg_name,
                    path=sg_path,
                    kind="generated_bloat",
                    profile=sg_prof,
                    now=now,
                    is_active=is_live,
                    workspace_path=workspace_dir,
                    workspace_exists=True,
                    session_base_dir=base_container,
                    extra_signals=("heuristic_brain", "knowledge_preserved"),
                    exclusions=exclusions,
                )
            )

    return out, truncated


def _probe_heuristic_roots(
    roots: Sequence[str],
    already_seen: set[str],
    *,
    now: float,
    min_size_bytes: int,
    measure_on_disk: bool,
    exclusions: tuple[str, ...],
    cancel: CancelToken | None,
    deadline: float | None,
) -> tuple[list[AgentArtifact], bool]:
    """Discover unknown/workspace-local brain directories and giant AI JSONL logs."""
    out: list[AgentArtifact] = []
    truncated = False
    stack: list[tuple[str, int]] = []
    for raw_root in roots:
        if not _is_safe_dir(raw_root):
            continue
        abs_r = os.path.abspath(raw_root)
        norm_r = os.path.normcase(os.path.realpath(abs_r))
        if norm_r in already_seen or any(
            _is_same_or_descendant(norm_r, s) for s in already_seen
        ):
            continue
        root_low = os.path.basename(os.path.normpath(abs_r)).lower()
        if root_low in (".agy", ".antigravity"):
            already_seen.add(norm_r)
            parent_ws = os.path.dirname(abs_r) or abs_r
            agy_items, agy_trunc = _probe_workspace_agy_dir(
                abs_r,
                parent_ws,
                already_seen,
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            )
            out.extend(agy_items)
            truncated = truncated or agy_trunc
            continue
        if root_low == ".system_generated":
            already_seen.add(norm_r)
            parent_dir = os.path.dirname(abs_r) or abs_r
            parent_name = os.path.basename(parent_dir) or parent_dir
            sg_prof = profile_path(
                abs_r,
                force_generated=True,
                measure_on_disk=measure_on_disk,
                cancel=cancel,
                deadline=deadline,
            )
            if sg_prof.total_bytes >= min_size_bytes:
                out.append(
                    _evaluate_artifact(
                        agent="generic_agent",
                        name=f"{parent_name}/.system_generated",
                        path=abs_r,
                        kind="generated_bloat",
                        profile=sg_prof,
                        now=now,
                        is_active=(
                            _has_active_lock_inside(parent_dir)
                            or _has_active_lock_inside(abs_r)
                        ),
                        workspace_path=parent_dir,
                        workspace_exists=True,
                        session_base_dir=parent_dir,
                        extra_signals=("heuristic_brain", "knowledge_preserved"),
                        exclusions=exclusions,
                    )
                )
            continue
        stack.append((abs_r, 0))

    while stack:
        if cancel is not None and cancel.stopped:
            truncated = True
            break
        if deadline is not None and time.monotonic() >= deadline:
            truncated = True
            break

        cur, depth = stack.pop()
        norm_cur = os.path.normcase(os.path.realpath(cur))
        if norm_cur in already_seen:
            continue

        try:
            scanner = os.scandir(cur)
        except OSError:
            continue

        with scanner:
            for entry in scanner:
                if cancel is not None and cancel.stopped:
                    truncated = True
                    break
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_reparse(entry, getattr(st, "st_file_attributes", 0)):
                    continue
                name_low = entry.name.lower()

                if stat.S_ISDIR(st.st_mode):
                    if name_low in _HEURISTIC_SKIP_DIRS:
                        continue
                    norm_child = os.path.normcase(os.path.realpath(entry.path))
                    if norm_child in already_seen:
                        continue
                    if any(_is_same_or_descendant(norm_child, s) for s in already_seen):
                        continue
                    # Never emit a directory as a monolithic generic_agent blob when
                    # Track A already surfaced specific children inside it.
                    if _has_seen_descendant(norm_child, already_seen):
                        if depth < MAX_HEURISTIC_DEPTH:
                            stack.append((entry.path, depth + 1))
                        continue

                    if name_low in _HEURISTIC_BRAIN_NAMES:
                        matched, detected_kind = _dir_looks_like_agent_brain(entry.path)
                        if matched:
                            already_seen.add(norm_child)
                            # For workspace .agy/.antigravity dirs, split transient subdirs
                            # and surgical .system_generated bloat while keeping .md docs.
                            if name_low in (".agy", ".antigravity"):
                                agy_items, agy_trunc = _probe_workspace_agy_dir(
                                    entry.path,
                                    cur,
                                    already_seen,
                                    now=now,
                                    min_size_bytes=min_size_bytes,
                                    measure_on_disk=measure_on_disk,
                                    exclusions=exclusions,
                                    cancel=cancel,
                                    deadline=deadline,
                                )
                                out.extend(agy_items)
                                truncated = truncated or agy_trunc
                                continue

                            # Surgical split in Track B too: if an unknown brain dir has
                            # .system_generated children (direct or per-session), target
                            # them individually so sibling .md knowledge files survive!
                            if detected_kind != "generated_bloat":
                                parent_name = os.path.basename(cur) or cur
                                nested_sg, nested_trunc = _find_nested_system_generated(
                                    entry.path,
                                    f"{parent_name}/{entry.name}",
                                    cancel=cancel,
                                    deadline=deadline,
                                )
                                truncated = truncated or nested_trunc
                                if nested_sg:
                                    entry_locked = _has_active_lock_inside(entry.path)
                                    norm_entry = os.path.normcase(os.path.realpath(entry.path))
                                    emitted_sg = False
                                    for sg_path, sg_name, base_container in nested_sg:
                                        if cancel is not None and cancel.stopped:
                                            truncated = True
                                            break
                                        if deadline is not None and time.monotonic() >= deadline:
                                            truncated = True
                                            break
                                        norm_sg = os.path.normcase(os.path.realpath(sg_path))
                                        if norm_sg in already_seen:
                                            continue
                                        sg_prof = profile_path(
                                            sg_path,
                                            force_generated=True,
                                            measure_on_disk=measure_on_disk,
                                            cancel=cancel,
                                            deadline=deadline,
                                        )
                                        if sg_prof.total_bytes >= min_size_bytes:
                                            norm_base = os.path.normcase(
                                                os.path.realpath(base_container)
                                            )
                                            is_sess = norm_base != norm_entry
                                            is_live = (
                                                entry_locked
                                                or _has_active_lock_inside(base_container)
                                                or _has_active_lock_inside(sg_path)
                                                or (
                                                    is_sess
                                                    and _has_recent_direct_file_write(
                                                        base_container, now
                                                    )
                                                )
                                            )
                                            out.append(
                                                _evaluate_artifact(
                                                    agent="generic_agent",
                                                    name=sg_name,
                                                    path=sg_path,
                                                    kind="generated_bloat",
                                                    profile=sg_prof,
                                                    now=now,
                                                    is_active=is_live,
                                                    workspace_path=cur,
                                                    workspace_exists=True,
                                                    session_base_dir=base_container,
                                                    extra_signals=(
                                                        "heuristic_brain",
                                                        "knowledge_preserved",
                                                    ),
                                                    exclusions=exclusions,
                                                )
                                            )
                                            emitted_sg = True
                                    if emitted_sg:
                                        continue

                            prof = profile_path(
                                entry.path,
                                force_generated=(detected_kind == "generated_bloat"),
                                measure_on_disk=measure_on_disk,
                                cancel=cancel,
                                deadline=deadline,
                            )
                            if prof.total_bytes >= min_size_bytes:
                                parent_name = os.path.basename(cur) or cur
                                out.append(
                                    _evaluate_artifact(
                                        agent="generic_agent",
                                        name=f"{parent_name}/{entry.name}",
                                        path=entry.path,
                                        kind=detected_kind,
                                        profile=prof,
                                        now=now,
                                        is_active=_has_active_lock_inside(entry.path),
                                        workspace_path=cur,
                                        workspace_exists=True,
                                        extra_signals=("heuristic_brain",),
                                        exclusions=exclusions,
                                    )
                                )
                            continue

                    if depth < MAX_HEURISTIC_DEPTH:
                        stack.append((entry.path, depth + 1))

                elif stat.S_ISREG(st.st_mode):
                    # Detect standalone giant AI JSONL transcript dumps (>= 2 MB or min_size_bytes)
                    jsonl_floor = max(min_size_bytes, 2 * 1024 * 1024)
                    if name_low.endswith(".jsonl") and st.st_size >= jsonl_floor:
                        norm_file = os.path.normcase(os.path.realpath(entry.path))
                        if norm_file in already_seen or any(
                            _is_same_or_descendant(norm_file, s) for s in already_seen
                        ):
                            continue
                        if _looks_like_ai_jsonl(entry.path):
                            already_seen.add(norm_file)
                            prof = profile_path(
                                entry.path,
                                force_generated=(name_low == "events.jsonl"),
                                measure_on_disk=measure_on_disk,
                                cancel=cancel,
                                deadline=deadline,
                            )
                            ws_path = _extract_cwd_from_jsonl(entry.path)
                            ws_exists = os.path.isdir(ws_path) if ws_path else None
                            out.append(
                                _evaluate_artifact(
                                    agent="generic_agent",
                                    name=f"Transcript: {entry.name}",
                                    path=entry.path,
                                    kind="generated_bloat"
                                    if name_low == "events.jsonl"
                                    else "session_transcript",
                                    profile=prof,
                                    now=now,
                                    is_active=(
                                        _is_lock_held(entry.path)
                                        or _is_lock_held(entry.path + ".lock")
                                    ),
                                    workspace_path=ws_path,
                                    workspace_exists=ws_exists,
                                    extra_signals=("heuristic_brain",),
                                    exclusions=exclusions,
                                )
                            )
    return out, truncated


# ---------------------------------------------------------------------------
# Public Analysis Entrypoint
# ---------------------------------------------------------------------------


def _discover_app_data_dirs(
    home: str,
    *,
    home_was_overridden: bool,
    local_override: str | os.PathLike[str] | None,
    roaming_override: str | os.PathLike[str] | None,
) -> tuple[list[str], list[str]]:
    """Resolve platform-appropriate local & roaming/config app-data roots.

    - Respects explicit overrides (including ``""`` for isolated tests).
    - On Windows: uses ``%LOCALAPPDATA%`` / ``%APPDATA%`` (with ``home/AppData`` fallback).
    - Off-Windows (Linux/macOS): discovers XDG (``~/.config``, ``~/.local/share``,
      ``~/.cache``) and macOS (``~/Library/Application Support``, ``~/Library/Caches``).
    """
    is_win = _is_windows()
    plat = sys.platform.lower()

    if local_override is not None:
        local_val = os.fspath(local_override)
        local_dirs = [local_val] if local_val else []
    elif is_win:
        local_dirs = []
        if not home_was_overridden:
            env_local = os.environ.get("LOCALAPPDATA", "").strip()
            if env_local:
                local_dirs.append(env_local)
        if home:
            local_dirs.append(os.path.join(home, "AppData", "Local"))
    else:
        local_dirs = []
        if plat == "darwin" and home:
            local_dirs.append(os.path.join(home, "Library", "Application Support"))
            local_dirs.append(os.path.join(home, "Library", "Caches"))
        if not home_was_overridden:
            for env_key in ("XDG_DATA_HOME", "XDG_CACHE_HOME"):
                env_val = os.environ.get(env_key, "").strip()
                if env_val:
                    local_dirs.append(env_val)
        if home:
            local_dirs.append(os.path.join(home, ".local", "share"))
            local_dirs.append(os.path.join(home, ".cache"))

    if roaming_override is not None:
        roaming_val = os.fspath(roaming_override)
        roaming_dirs = [roaming_val] if roaming_val else []
    elif is_win:
        roaming_dirs = []
        if not home_was_overridden:
            env_roam = os.environ.get("APPDATA", "").strip()
            if env_roam:
                roaming_dirs.append(env_roam)
        if home:
            roaming_dirs.append(os.path.join(home, "AppData", "Roaming"))
    else:
        roaming_dirs = []
        if plat == "darwin" and home:
            roaming_dirs.append(os.path.join(home, "Library", "Application Support"))
        if not home_was_overridden:
            env_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
            if env_cfg:
                roaming_dirs.append(env_cfg)
        if home:
            roaming_dirs.append(os.path.join(home, ".config"))

    return _as_dir_list(local_dirs), _as_dir_list(roaming_dirs)


def _discover_onedrive_roots() -> list[str]:
    """Return existing Windows OneDrive root directories from standard env vars."""
    if not _is_windows():
        return []
    candidates = [
        os.environ.get(key, "").strip()
        for key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
    ]
    return [d for d in _as_dir_list(candidates) if os.path.isdir(d)]


def analyze_agent_artifacts(
    *,
    scope: str = "agents",
    extra_roots: Sequence[str] | None = None,
    home_override: str | os.PathLike[str] | None = None,
    local_appdata_override: str | os.PathLike[str] | None = None,
    roaming_appdata_override: str | os.PathLike[str] | None = None,
    min_size_bytes: int = 64 * 1024,
    volume_filter: Iterable[str] | None = None,
    settings: Settings | None = None,
    cancel: CancelToken | None = None,
    budget_s: float | None = DEFAULT_BUDGET_S,
) -> AgentAnalysisResult:
    """Search and analyze AI agent brain/session/cache artifacts using 7 signals."""
    t0 = time.monotonic()
    now = time.time()
    active_settings = settings or load_settings()
    exclusions = active_settings.exclusions
    measure_on_disk = active_settings.size_on_disk
    deadline = None if budget_s is None else t0 + budget_s

    home_was_overridden = home_override is not None
    home = (
        os.fspath(home_override) if home_override is not None else os.path.expanduser("~")
    )
    local_dirs, roaming_dirs = _discover_app_data_dirs(
        home,
        home_was_overridden=home_was_overridden,
        local_override=local_appdata_override,
        roaming_override=roaming_appdata_override,
    )
    onedrive_roots = [] if home_was_overridden else _discover_onedrive_roots()
    extra_archive_roots = [os.path.join(od, "Antigravity-Archive") for od in onedrive_roots]

    scanned_roots: list[str] = []
    items: list[AgentArtifact] = []
    truncated = False
    vol_set: set[str] | None = None
    if volume_filter:
        raw_vols: Iterable[object] = (
            (volume_filter,) if isinstance(volume_filter, str) else volume_filter
        )
        norm_vols: set[str] = set()
        for v in raw_vols:
            if not isinstance(v, str):
                continue
            stripped = v.strip()
            if stripped == "/":
                norm_vols.add("/")
                continue
            ltr = stripped.rstrip(":\\/").upper()
            if ltr:
                norm_vols.add(ltr)
        if norm_vols:
            vol_set = norm_vols

    def _matches_vol(p: str) -> bool:
        if vol_set is None or not p:
            return True
        return _path_volume_key(p) in vol_set

    run_track_a = (
        (scope in ("agents", "all") or not os.path.isdir(scope))
        and bool(home)
        and os.path.isdir(home)
        and (
            vol_set is None
            or _matches_vol(home)
            or any(_matches_vol(d) for d in local_dirs)
            or any(_matches_vol(d) for d in roaming_dirs)
        )
    )
    if run_track_a:
        scanned_roots.append(home)
        probes = (
            lambda: _probe_antigravity(
                home,
                local_app=local_dirs,
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
                extra_archive_roots=extra_archive_roots,
            ),
            lambda: _probe_codex(
                home,
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            ),
            lambda: _probe_copilot(
                home,
                local_dirs,
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            ),
            lambda: _probe_claude(
                home,
                local_app=local_dirs,
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            ),
            lambda: _probe_kiro_qoder_orca_others(
                home,
                local_dirs,
                roaming_dirs,
                now=now,
                min_size_bytes=min_size_bytes,
                measure_on_disk=measure_on_disk,
                exclusions=exclusions,
                cancel=cancel,
                deadline=deadline,
            ),
        )
        with ThreadPoolExecutor(max_workers=5, thread_name_prefix="adc-agt") as ex:
            futs = [ex.submit(fn) for fn in probes]
            for fut in futs:
                items.extend(fut.result())

    heuristic_roots: list[str] = []
    if extra_roots:
        heuristic_roots.extend(r for r in extra_roots if os.path.isdir(r) and _matches_vol(r))
    if scope == "all":
        heuristic_roots.extend(r for r in discover_project_roots() if _matches_vol(r))
        for od in onedrive_roots:
            for sub in ("PROJECT", "Projects", "dev", "repos", "workspace"):
                cand = os.path.join(od, sub)
                if _is_safe_dir(cand) and _matches_vol(cand):
                    heuristic_roots.append(cand)
    elif os.path.isdir(scope) and _matches_vol(scope):
        heuristic_roots.append(os.path.abspath(scope))

    if heuristic_roots:
        already_seen = {os.path.normcase(os.path.realpath(it.path)) for it in items}
        scanned_roots.extend(heuristic_roots)
        extra_items, h_trunc = _probe_heuristic_roots(
            heuristic_roots,
            already_seen,
            now=now,
            min_size_bytes=min_size_bytes,
            measure_on_disk=measure_on_disk,
            exclusions=exclusions,
            cancel=cancel,
            deadline=deadline,
        )
        items.extend(extra_items)
        truncated = truncated or h_trunc

    # Deduplicate by canonical realpath AND eliminate ancestor/child overlaps
    # (always prefer the deeper, surgical child so bytes are never double-counted).
    vol_filtered: list[tuple[str, AgentArtifact]] = []
    seen_exact: set[str] = set()
    for item in items:
        if vol_set is not None:
            item_vol = item.volume.upper() if item.volume else _path_volume_key(item.path)
            if item_vol not in vol_set:
                continue
        norm = os.path.normcase(os.path.realpath(item.path))
        if norm in seen_exact:
            continue
        seen_exact.add(norm)
        vol_filtered.append((norm, item))

    # Keep deepest paths first so an ancestor is dropped whenever a surgical child exists.
    vol_filtered.sort(key=lambda pair: len(pair[0]), reverse=True)
    deduped: list[AgentArtifact] = []
    kept_norms: list[str] = []
    for norm, item in vol_filtered:
        if any(_is_same_or_descendant(kept, norm) for kept in kept_norms):
            continue
        kept_norms.append(norm)
        deduped.append(item)
        if item.profile.truncated:
            truncated = True

    # Sort: safe_clean first -> review -> keep, then biggest size descending
    tier_rank = {"safe_clean": 0, "review": 1, "keep": 2}
    deduped.sort(key=lambda x: (tier_rank.get(x.recommendation, 9), -x.size, x.path.lower()))

    res = AgentAnalysisResult(
        scope=scope,
        items=deduped,
        scanned_roots=list(dict.fromkeys(scanned_roots)),
        truncated=truncated,
        elapsed_s=time.monotonic() - t0,
    )
    for item in deduped:
        res.total_bytes += item.size
        if item.is_active:
            res.active_count += 1
        if item.recommendation == "safe_clean":
            res.safe_reclaimable_bytes += item.size
            res.safe_count += 1
        elif item.recommendation == "review":
            res.review_bytes += item.size
            res.review_count += 1
        else:
            res.keep_count += 1
        bucket = res.by_agent.setdefault(item.agent, {"count": 0, "size": 0, "safe_size": 0})
        bucket["count"] += 1
        bucket["size"] += item.size
        if item.recommendation == "safe_clean":
            bucket["safe_size"] += item.size

    return res


# ---------------------------------------------------------------------------
# Tokenized Two-Stage Safe Cleanup (AgentPlanStore)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentPlanItem:
    node_id: str
    agent: str
    name: str
    path: str
    kind: str
    recommendation: str
    delete_mode: str  # "hard" | "recycle"
    est_bytes: int
    est_files: int
    skipped_reason: str | None = None
    session_id: str | None = None
    session_base_dir: str | None = None
    canonical_path: str = ""
    ai_verdict: str | None = None
    ai_backend: str | None = None
    ai_confidence: int | None = None
    ai_summary: str = ""

    @property
    def runnable(self) -> bool:
        return self.skipped_reason is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "agent": self.agent,
            "name": self.name,
            "path": self.path,
            "kind": self.kind,
            "recommendation": self.recommendation,
            "delete_mode": self.delete_mode,
            "est_bytes": self.est_bytes,
            "est_files": self.est_files,
            "runnable": self.runnable,
            "skipped_reason": self.skipped_reason,
            "ai_verdict": self.ai_verdict,
            "ai_backend": self.ai_backend,
            "ai_confidence": self.ai_confidence,
            "ai_summary": self.ai_summary,
        }


@dataclass(frozen=True)
class AgentCleanPlan:
    token: str
    created_at: float
    expires_at: float
    items: tuple[AgentPlanItem, ...]
    exclusions: tuple[str, ...]

    @property
    def runnable(self) -> tuple[AgentPlanItem, ...]:
        return tuple(item for item in self.items if item.runnable)

    @property
    def est_total(self) -> int:
        return sum(item.est_bytes for item in self.runnable)

    @property
    def has_hard_delete(self) -> bool:
        return any(item.delete_mode == "hard" for item in self.runnable)

    def as_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "est_total": self.est_total,
            "runnable_count": len(self.runnable),
            "skipped_count": len(self.items) - len(self.runnable),
            "has_hard_delete": self.has_hard_delete,
            "items": [item.as_dict() for item in self.items],
        }


@dataclass
class AgentCleanOutcome:
    deleted_items: int = 0
    skipped_items: int = 0
    failed_items: int = 0
    files_deleted: int = 0
    reclaimed_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    report_job_id: str | None = None
    per_item: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "deleted_items": self.deleted_items,
            "skipped_items": self.skipped_items,
            "failed_items": self.failed_items,
            "files_deleted": self.files_deleted,
            "reclaimed_bytes": self.reclaimed_bytes,
            "errors": list(self.errors[:16]),
            "report_job_id": self.report_job_id,
        }


class AgentPlanStore:
    """In-memory single-use TTL store for agent cleanup preview tokens."""

    def __init__(self, *, ttl_s: float = PLAN_TTL_S, max_live: int = MAX_LIVE_PLANS) -> None:
        self._ttl_s = ttl_s
        self._max_live = max_live
        self._lock = threading.Lock()
        self._plans: dict[str, AgentCleanPlan] = {}
        self._spent: set[str] = set()

    def put(self, plan: AgentCleanPlan) -> None:
        with self._lock:
            now = time.time()
            expired = [k for k, p in self._plans.items() if p.expires_at <= now]
            for k in expired:
                self._plans.pop(k, None)
            while len(self._plans) >= self._max_live:
                oldest = next(iter(self._plans))
                self._plans.pop(oldest, None)
            self._plans[plan.token] = plan

    def spend(self, token: str) -> AgentCleanPlan:
        with self._lock:
            if token in self._spent:
                raise SpentPlanError("agent clean plan token was already spent")
            plan = self._plans.pop(token, None)
            if plan is None:
                raise UnknownPlanError("unknown agent clean plan token")
            if time.time() > plan.expires_at:
                raise ExpiredPlanError("agent clean plan token expired")
            self._spent.add(token)
            if len(self._spent) > 256:
                self._spent = set(list(self._spent)[-128:])
            return plan


_default_store = AgentPlanStore()


def agent_plan_store() -> AgentPlanStore:
    return _default_store


def _agy_session_running_in_db(base_dir: str, sid: str) -> bool:
    """Re-query Antigravity SQLite DB read-only for live running status of *sid*."""
    db_path = os.path.join(base_dir, "conversation_summaries.db")
    if not Path(db_path).is_file():
        return False
    try:
        with _open_sqlite_ro(db_path, timeout=1.5) as con:
            row = con.execute(
                "SELECT status, not_fully_idle FROM conversation_summaries "
                "WHERE conversation_id = ?",
                (sid,),
            ).fetchone()
            if row is not None:
                status = str(row[0] or "")
                not_idle = bool(row[1])
                return not_idle or status == "CASCADE_RUN_STATUS_RUNNING"
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            _log.warning("Antigravity DB locked during liveness check for %s: %s", sid, exc)
            return True
        _log.debug("Antigravity DB operational error for %s: %s", sid, exc)
    except (sqlite3.Error, OSError, ValueError) as exc:
        _log.debug("Could not re-query Antigravity DB %s: %s", db_path, exc)
    return False


def _is_artifact_live_now(item: AgentPlanItem) -> bool:
    """Re-verify right before deletion that an agent session did not just wake up."""
    if not os.path.lexists(item.path) or _is_reparse_path(item.path):
        return False
    now = time.time()
    if os.path.isdir(item.path):
        if _has_active_lock_inside(item.path):
            return True
        prof = profile_path(item.path, measure_on_disk=False, max_entries=4000)
        if prof.latest_mtime > 0 and (now - prof.latest_mtime) < ACTIVE_WRITE_WINDOW_S:
            return True
    elif Path(item.path).is_file():
        if _is_lock_held(item.path) or _is_lock_held(item.path + ".lock"):
            return True
        for sfx in ("-wal", "-shm"):
            if _is_lock_held(item.path + sfx):
                return True
        with contextlib.suppress(OSError):
            mtime = os.lstat(item.path).st_mtime
            if mtime > 0 and (now - mtime) < ACTIVE_WRITE_WINDOW_S:
                return True
    if item.session_base_dir:
        if _has_active_lock_inside(item.session_base_dir):
            return True
        if (
            item.agent == "generic_agent"
            and item.kind == "generated_bloat"
            and os.path.basename(os.path.normpath(item.session_base_dir)).lower()
            not in (".agy", ".antigravity", "brain")
            and _has_recent_direct_file_write(item.session_base_dir, now)
        ):
            return True
        if item.session_id:
            lock_file = os.path.join(item.session_base_dir, "presence", f"{item.session_id}.lock")
            if _is_lock_held(lock_file):
                return True
            if _agy_session_running_in_db(item.session_base_dir, item.session_id):
                return True
    return False


def _hard_remove_file(path: str) -> str | None:
    """Delete one file with Windows long-path and read-only retry. Returns error or None."""
    target = win.long_path(path) if win.IS_WINDOWS else path
    retried = False
    while True:
        try:
            os.remove(target)
            return None
        except FileNotFoundError:
            return None
        except OSError as exc:
            if not retried:
                retried = True
                with contextlib.suppress(OSError):
                    os.chmod(target, stat.S_IWRITE)
                    continue
            return exc.strerror or str(exc)


def _cleanup_agy_session_meta(base_dir: str, sid: str) -> None:
    """Drop stale presence lockfile and conversation_summaries row when no session files remain."""
    brain_dir = os.path.join(base_dir, "brain", sid)
    conv_db = os.path.join(base_dir, "conversations", f"{sid}.db")
    conv_pb = os.path.join(base_dir, "conversations", f"{sid}.pb")
    if os.path.exists(brain_dir) or os.path.exists(conv_db) or os.path.exists(conv_pb):
        return
    lock_file = os.path.join(base_dir, "presence", f"{sid}.lock")
    if Path(lock_file).is_file() and not _is_lock_held(lock_file):
        with contextlib.suppress(OSError):
            os.remove(lock_file)
    db_path = os.path.join(base_dir, "conversation_summaries.db")
    if Path(db_path).is_file():
        with (
            contextlib.suppress(sqlite3.Error, OSError, ValueError),
            contextlib.closing(sqlite3.connect(db_path, timeout=2.0)) as con,
            con,
        ):
            con.execute(
                "DELETE FROM conversation_summaries WHERE conversation_id = ?",
                (sid,),
            )


def _extract_ai_verdict_meta(
    raw: Any,
) -> tuple[str | None, str | None, int | None, str, bool]:
    """Read ``(verdict, backend, confidence, summary, clamped)`` from an ``AiVerdict`` or dict."""
    if raw is None:
        return None, None, None, "", False
    if isinstance(raw, Mapping):
        v = raw.get("verdict")
        b = raw.get("backend_used")
        c = raw.get("confidence")
        s = raw.get("summary_en") or raw.get("summary_vi") or ""
        clamped = bool(raw.get("guard_clamped", False))
    else:
        v = getattr(raw, "verdict", None)
        b = getattr(raw, "backend_used", None)
        c = getattr(raw, "confidence", None)
        s = getattr(raw, "summary_en", "") or getattr(raw, "summary_vi", "") or ""
        clamped = bool(getattr(raw, "guard_clamped", False))
    v_str = str(v).strip().lower() if isinstance(v, str) and v.strip() else None
    b_str = str(b).strip() if isinstance(b, str) and b.strip() else None
    c_int = int(c) if isinstance(c, int) and not isinstance(c, bool) else None
    return v_str, b_str, c_int, str(s).strip()[:200], clamped


def plan_agent_clean(
    artifacts_by_id: dict[str, AgentArtifact],
    node_ids: Sequence[str],
    *,
    delete_mode: str = "auto",
    settings: Settings | None = None,
    store: AgentPlanStore | None = None,
    ai_verdicts: Mapping[str, Any] | None = None,
) -> AgentCleanPlan:
    """Dry-run selected agent artifacts, enforce Guard + liveness + AI verdicts, and mint token."""
    active_settings = settings or load_settings()
    mode_norm = (
        delete_mode if delete_mode in ("auto", "auto_ai", "recycle", "hard") else "auto"
    )
    require_ai_safe = mode_norm == "auto_ai"
    # AI-approved items in Agent Auto-Clean are permanently deleted so physical disk
    # space rises immediately instead of lingering in $Recycle.Bin (free_delta = 0).
    eff_mode_norm = "hard" if require_ai_safe else mode_norm
    items: list[AgentPlanItem] = []

    for nid in dict.fromkeys(node_ids):
        art = artifacts_by_id.get(nid)
        if art is None:
            continue
        chosen_mode = art.default_delete_mode if eff_mode_norm == "auto" else eff_mode_norm
        skipped: str | None = None
        canonical = os.path.realpath(os.path.abspath(art.path))
        ai_verdict, ai_backend, ai_conf, ai_summary, ai_clamped = _extract_ai_verdict_meta(
            (ai_verdicts or {}).get(nid)
        )

        if art.is_active:
            skipped = "active session is protected"
        elif _path_escapes_parent(art.path):
            skipped = "blocked reparse point or junction"
        elif art.is_protected or not _guard_allows(art.path, exclusions=active_settings.exclusions):
            skipped = "blocked by Guard or user exclusions"
        elif not os.path.lexists(art.path):
            skipped = "path no longer exists"
        elif art.kind == "knowledge_store":
            skipped = "curated knowledge store is protected"
        elif ai_verdict == "keep":
            skipped = f"protected by AI Agent ({ai_backend or 'advisor'}: keep)"
        elif require_ai_safe and (ai_verdict != "safe_clean" or ai_clamped):
            skipped = "requires AI Agent safe_clean approval"

        eff_rec = (
            ai_verdict if ai_verdict in ("safe_clean", "review", "keep") else art.recommendation
        )
        items.append(
            AgentPlanItem(
                node_id=art.node_id,
                agent=art.agent,
                name=art.name,
                path=art.path,
                kind=art.kind,
                recommendation=eff_rec,
                delete_mode=chosen_mode,
                est_bytes=art.size if skipped is None else 0,
                est_files=art.files if skipped is None else 0,
                skipped_reason=skipped,
                session_id=art.session_id,
                session_base_dir=art.session_base_dir,
                canonical_path=canonical,
                ai_verdict=ai_verdict,
                ai_backend=ai_backend,
                ai_confidence=ai_conf,
                ai_summary=ai_summary,
            )
        )

    now = time.time()
    token = uuid.uuid4().hex
    plan = AgentCleanPlan(
        token=token,
        created_at=now,
        expires_at=now + PLAN_TTL_S,
        items=tuple(items),
        exclusions=active_settings.exclusions,
    )
    (store or _default_store).put(plan)
    return plan


def _outcome_row(
    item: AgentPlanItem,
    *,
    reclaimed: int = 0,
    files_deleted: int = 0,
    skipped_reason: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "node_id": item.node_id,
        "agent": item.agent,
        "name": item.name,
        "kind": item.kind,
        "delete_mode": item.delete_mode,
        "reclaimed": reclaimed,
        "files_deleted": files_deleted,
        "skipped_reason": skipped_reason,
        "error": error,
        "ai_verdict": item.ai_verdict,
        "ai_backend": item.ai_backend,
        "ai_confidence": item.ai_confidence,
        "ai_summary": item.ai_summary,
    }


def execute_agent_clean(
    token: str,
    *,
    store: AgentPlanStore | None = None,
) -> AgentCleanOutcome:
    """Redeem a single-use plan token and delete verified agent artifacts safely."""
    plan = (store or _default_store).spend(token)
    outcome = AgentCleanOutcome()

    for item in plan.items:
        if not item.runnable:
            outcome.skipped_items += 1
            outcome.per_item.append(_outcome_row(item, skipped_reason=item.skipped_reason))
            continue
        if not os.path.lexists(item.path):
            outcome.skipped_items += 1
            outcome.per_item.append(_outcome_row(item, skipped_reason="path no longer exists"))
            continue
        # TOCTOU junction/symlink defense: refuse any reparse point or realpath drift
        if _path_escapes_parent(item.path):
            outcome.skipped_items += 1
            err_msg = f"{item.name}: refused reparse point or junction redirect"
            outcome.errors.append(err_msg)
            outcome.per_item.append(
                _outcome_row(item, skipped_reason="refused reparse point", error=err_msg)
            )
            continue
        real_now = os.path.realpath(os.path.abspath(item.path))
        if item.canonical_path and os.path.normcase(real_now) != os.path.normcase(
            item.canonical_path
        ):
            outcome.skipped_items += 1
            err_msg = f"{item.name}: path changed target after preview"
            outcome.errors.append(err_msg)
            outcome.per_item.append(
                _outcome_row(item, skipped_reason="path drift after preview", error=err_msg)
            )
            continue
        if _is_artifact_live_now(item):
            outcome.skipped_items += 1
            outcome.per_item.append(_outcome_row(item, skipped_reason="session became active"))
            continue

        try:
            anchor = item.canonical_path or real_now
            guard = Guard(roots=(anchor,), exclusions=plan.exclusions)
            checked = guard.check(item.path)
        except (GuardError, ValueError, OSError) as exc:
            outcome.skipped_items += 1
            err_msg = f"{item.name}: {exc}"
            outcome.errors.append(err_msg)
            outcome.per_item.append(
                _outcome_row(item, skipped_reason="blocked by Guard", error=err_msg)
            )
            continue

        before_prof = profile_path(checked, measure_on_disk=False)
        before_bytes = before_prof.total_bytes
        before_files = before_prof.files

        deleted_ok = False
        item_err: str | None = None
        if item.delete_mode == "recycle" and win.IS_WINDOWS:
            shell = win.recycle_delete([checked])
            deleted_ok = shell.ok
            if not deleted_ok and not shell.aborted:
                item_err = f"{item.name}: recycle failed ({shell.code})"
                outcome.errors.append(item_err)
        else:
            if os.path.isdir(checked):
                ctx = CleanContext(
                    target_id=f"agent_{item.agent}",
                    paths=(checked,),
                    guard=guard,
                    cancel=CancelToken(),
                    dry_run=False,
                    min_age_hours=0,
                )
                strat_res = HardDelete().execute(ctx)
                remove_dir(checked)
                deleted_ok = not os.path.exists(checked) or (
                    strat_res.files_deleted > 0
                    and strat_res.files_locked == 0
                    and strat_res.denied == 0
                )
            else:
                hard_err = _hard_remove_file(checked)
                if hard_err is None:
                    deleted_ok = True
                else:
                    item_err = f"{item.name}: {hard_err}"
                    outcome.errors.append(item_err)

        still_exists = os.path.exists(checked)
        after_prof = (
            profile_path(checked, measure_on_disk=False) if still_exists else ContentProfile()
        )
        reclaimed = max(0, before_bytes - after_prof.total_bytes)
        removed_files = (
            before_files if not still_exists else max(0, before_files - after_prof.files)
        )

        if (not still_exists) or reclaimed > 0 or removed_files > 0 or deleted_ok:
            outcome.deleted_items += 1
            outcome.reclaimed_bytes += reclaimed
            outcome.files_deleted += removed_files
            outcome.per_item.append(
                _outcome_row(item, reclaimed=reclaimed, files_deleted=removed_files)
            )
            # If primary SQLite conversation DB was deleted, remove unlocked -wal/-shm sidecars
            if not still_exists and checked.lower().endswith(".db"):
                for sfx in ("-wal", "-shm"):
                    sidecar = checked + sfx
                    if (
                        Path(sidecar).is_file()
                        and not _is_reparse_path(sidecar)
                        and not _is_lock_held(sidecar)
                    ):
                        _hard_remove_file(sidecar)
            # Clean stale Antigravity session metadata ONLY when whole brain/session was removed
            if (
                item.agent == "antigravity"
                and item.kind in ("session_transcript", "subagent_session")
                and item.session_base_dir
                and item.session_id
                and not still_exists
            ):
                _cleanup_agy_session_meta(item.session_base_dir, item.session_id)
        else:
            outcome.failed_items += 1
            outcome.per_item.append(
                _outcome_row(
                    item,
                    reclaimed=0,
                    files_deleted=0,
                    error=item_err or "delete made no progress",
                )
            )

    _log.info(
        "agent_clean: deleted=%d skipped=%d failed=%d reclaimed=%d",
        outcome.deleted_items,
        outcome.skipped_items,
        outcome.failed_items,
        outcome.reclaimed_bytes,
    )
    return outcome
