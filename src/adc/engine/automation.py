r"""Anti-0MB Low-Disk Automation & Disk Guard Engine.

Prevents sudden 0 MB disk-choke episodes (especially on ``C:`` during heavy AI
agent sessions) via a continuous low-overhead volume pressure monitor and
tiered, strictly SAFE unattended emergency cleanup.

Key Safety Invariants:
1. **SAFE-tier catalogue targets only**: unattended emergency runs NEVER touch
   ``CAUTION``, ``DANGEROUS``, or ``standalone`` catalogue rows.
2. **Surgical AI bloat only**: when ``clean_agent_bloat`` is enabled, emergency
   cleanup ONLY touches artifacts classified as ``recommendation == "safe_clean"``
   with ``kind in ("generated_bloat", "temp_cache")`` that are NOT active/locked
   and NOT Guard-protected — preserving human markdown, plans, code, skills,
   and every active agent session.
3. **Cooldown anti-thrashing**: enforces ``cooldown_min`` between automatic
   cleanups so a chronically full disk cannot enter a tight cleanup loop.
4. **Zero-write healthy check**: polling a healthy volume writes zero bytes to
   disk and executes in < 2 ms via ``shutil.disk_usage``.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from . import agent_analyzer, schedule
from . import platform_win as win
from .audit import get as get_logger
from .cleaner import new_job, run_clean
from .cleaner import plan as build_plan
from .paths import ensure, local_dir, roaming_dir
from .settings import load as load_settings
from .targets import Risk, schedulable
from .volumes import Volume, fixed_volumes, free_space, volume_letter

_log = get_logger("automation")

GIB: Final[int] = 1024 * 1024 * 1024
MAX_HISTORY_EVENTS: Final = 50
NON_PROFILE_AGENT_BUDGET_S: Final[float] = 20.0
GUARD_DAEMON_MUTEX: Final[str] = r"Local\DiskCleanUp.DiskGuardDaemon"

_guard_run_lock = threading.Lock()
# In-memory cooldown fallback keyed by guard_history_file() path so cooldown still
# prevents tight thrashing even when guard_history.json cannot be written at 0 MB.
_last_cleaned_mem: dict[str, float] = {}


def _safe_int(raw: object, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float | str):
        try:
            val = float(raw)
        except (TypeError, ValueError, OverflowError):
            return default
        if val != val or val in (float("inf"), float("-inf")):
            return default
        return int(val)
    return default


def _normalize_vol_token(item: object) -> str | None:
    if not isinstance(item, str):
        return None
    stripped = item.strip()
    if stripped == "/":
        return "/"
    letter = stripped.rstrip(":\\/").upper()
    if len(letter) == 1 and "A" <= letter <= "Z":
        return letter
    return None


def _clean_letters(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list | tuple):
        return ("C",)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        tok = _normalize_vol_token(item)
        if tok is not None and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return tuple(out)


def _path_str(val: object) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, os.PathLike):
        raw = os.fspath(val)
        return raw if isinstance(raw, str) else ""
    return ""


def _normalize_vol_filter(raw: object) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        tok = _normalize_vol_token(raw)
        return (tok,) if tok is not None else None
    if isinstance(raw, bytes):
        return None
    if isinstance(raw, Iterable):
        out: list[str] = []
        seen: set[str] = set()
        for item in raw:
            tok = _normalize_vol_token(item)
            if tok is not None and tok not in seen:
                seen.add(tok)
                out.append(tok)
        return tuple(out) if out else None
    return None


def _needs_project_scope(
    vol_filter: Sequence[object] | None,
    akw: Mapping[str, Any],
) -> bool:
    """Return True if any pressured drive lies outside home/LOCALAPPDATA/APPDATA.

    Track A in ``agent_analyzer`` only inspects user-profile directories. When a
    non-profile project drive (e.g. ``E:`` or ``D:``) is under low-disk pressure,
    leaving ``scope='agents'`` skips Track A and never runs Track B, scanning zero
    folders on that volume.
    """
    if not vol_filter:
        return False
    target_vols = {
        tok
        for v in vol_filter
        if (tok := _normalize_vol_token(v)) is not None
    }
    if not target_vols:
        return False
    home_p = akw.get("home_override")
    if home_p is None:
        home_p = os.path.expanduser("~")
    local_p = akw.get("local_appdata_override")
    if local_p is None:
        local_p = os.environ.get("LOCALAPPDATA", "")
    roaming_p = akw.get("roaming_appdata_override")
    if roaming_p is None:
        roaming_p = os.environ.get("APPDATA", "")

    profile_vols: set[str] = set()
    for ps in (_path_str(p) for p in (home_p, local_p, roaming_p)):
        if not ps:
            continue
        if ps.startswith("/") and not (len(ps) >= 3 and ps[1].isalpha() and ps[2] == ":"):
            profile_vols.add("/")
            continue
        ltr = volume_letter(ps).upper()
        if ltr:
            profile_vols.add(ltr)
        elif not win.IS_WINDOWS or sys.platform != "win32":
            profile_vols.add("/")
    return any(vol not in profile_vols for vol in target_vols)


def _clamp_float(raw: object, fallback: float, *, low: float, high: float) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return fallback
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return fallback
    if val != val or val in (float("inf"), float("-inf")):
        return fallback
    return round(max(low, min(high, val)), 2)


def _clamp_int(raw: object, fallback: int, *, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return fallback
    try:
        val = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return fallback
    return max(low, min(high, val))


@dataclass(frozen=True)
class DiskGuardConfig:
    """Validated configuration for Anti-0MB Disk Guard automation."""

    enabled: bool = False
    watch_volumes: tuple[str, ...] = ("C",)
    warn_free_gb: float = 5.0
    critical_free_gb: float = 2.0
    critical_free_pct: int = 5
    check_interval_min: int = 15
    cooldown_min: int = 30
    clean_safe_targets: bool = True
    clean_agent_bloat: bool = True
    include_recycle_bin: bool = True
    notify: bool = True
    register_os_task: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "watch_volumes": list(self.watch_volumes),
            "warn_free_gb": self.warn_free_gb,
            "critical_free_gb": self.critical_free_gb,
            "critical_free_pct": self.critical_free_pct,
            "check_interval_min": self.check_interval_min,
            "cooldown_min": self.cooldown_min,
            "clean_safe_targets": self.clean_safe_targets,
            "clean_agent_bloat": self.clean_agent_bloat,
            "include_recycle_bin": self.include_recycle_bin,
            "notify": self.notify,
            "register_os_task": self.register_os_task,
        }

    @classmethod
    def from_dict(cls, raw: object) -> DiskGuardConfig:
        if not isinstance(raw, Mapping):
            return cls()
        blank = cls()
        warn_gb = _clamp_float(
            raw.get("warn_free_gb"), blank.warn_free_gb, low=0.5, high=500.0
        )
        crit_gb = _clamp_float(
            raw.get("critical_free_gb"), blank.critical_free_gb, low=0.2, high=250.0
        )
        if crit_gb > warn_gb:
            crit_gb = warn_gb
        vols = _clean_letters(raw.get("watch_volumes")) if "watch_volumes" in raw else ("C",)
        return cls(
            enabled=raw.get("enabled") is True,
            watch_volumes=vols,
            warn_free_gb=warn_gb,
            critical_free_gb=crit_gb,
            critical_free_pct=_clamp_int(
                raw.get("critical_free_pct"), blank.critical_free_pct, low=1, high=50
            ),
            check_interval_min=_clamp_int(
                raw.get("check_interval_min"), blank.check_interval_min, low=5, high=180
            ),
            cooldown_min=_clamp_int(
                raw.get("cooldown_min"), blank.cooldown_min, low=5, high=1440
            ),
            clean_safe_targets=raw.get("clean_safe_targets") is not False,
            clean_agent_bloat=raw.get("clean_agent_bloat") is not False,
            include_recycle_bin=raw.get("include_recycle_bin") is not False,
            notify=raw.get("notify") is not False,
            register_os_task=raw.get("register_os_task") is not False,
        )


@dataclass(frozen=True)
class VolumePressure:
    """Live disk pressure reading for one watched volume."""

    letter: str
    root: str
    display_name: str
    total_bytes: int
    free_bytes: int
    free_gb: float
    free_pct: float
    status: str  # "ok" | "warning" | "critical"
    shortfall_bytes: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "letter": self.letter,
            "root": self.root,
            "display_name": self.display_name,
            "total_bytes": self.total_bytes,
            "free_bytes": self.free_bytes,
            "free_gb": round(self.free_gb, 2),
            "free_pct": round(self.free_pct, 2),
            "status": self.status,
            "shortfall_bytes": self.shortfall_bytes,
        }


@dataclass(frozen=True)
class GuardEvent:
    """One recorded check, dry-run, or emergency cleanup event."""

    ts: float
    trigger: str  # "auto" | "manual_rescue" | "dry_run" | "cli"
    action: str  # cleaned | dry_run | noop_healthy | noop_cooldown | skipped_busy | error
    pressured_volumes: tuple[str, ...]
    reclaimed_bytes: int
    safe_targets_reclaimed: int
    agent_bloat_reclaimed: int
    files_deleted: int
    free_before: dict[str, int] = field(default_factory=dict)
    free_after: dict[str, int] = field(default_factory=dict)
    note_vi: str = ""
    note_en: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "trigger": self.trigger,
            "action": self.action,
            "pressured_volumes": list(self.pressured_volumes),
            "reclaimed_bytes": self.reclaimed_bytes,
            "safe_targets_reclaimed": self.safe_targets_reclaimed,
            "agent_bloat_reclaimed": self.agent_bloat_reclaimed,
            "files_deleted": self.files_deleted,
            "free_before": dict(self.free_before),
            "free_after": dict(self.free_after),
            "note_vi": self.note_vi,
            "note_en": self.note_en,
        }

    @classmethod
    def from_dict(cls, raw: object) -> GuardEvent | None:
        if not isinstance(raw, Mapping):
            return None
        try:
            ts = float(raw.get("ts", 0.0))
        except (TypeError, ValueError):
            ts = 0.0
        vols_raw = raw.get("pressured_volumes")
        vols = (
            tuple(str(v) for v in vols_raw if isinstance(v, str))
            if isinstance(vols_raw, list | tuple)
            else ()
        )
        fb = raw.get("free_before")
        fa = raw.get("free_after")
        free_before = (
            {str(k): _safe_int(v, 0) for k, v in fb.items()} if isinstance(fb, Mapping) else {}
        )
        free_after = (
            {str(k): _safe_int(v, 0) for k, v in fa.items()} if isinstance(fa, Mapping) else {}
        )
        return cls(
            ts=ts,
            trigger=str(raw.get("trigger", "auto")),
            action=str(raw.get("action", "noop_healthy")),
            pressured_volumes=vols,
            reclaimed_bytes=max(0, _safe_int(raw.get("reclaimed_bytes"), 0)),
            safe_targets_reclaimed=max(0, _safe_int(raw.get("safe_targets_reclaimed"), 0)),
            agent_bloat_reclaimed=max(0, _safe_int(raw.get("agent_bloat_reclaimed"), 0)),
            files_deleted=max(0, _safe_int(raw.get("files_deleted"), 0)),
            free_before=free_before,
            free_after=free_after,
            note_vi=str(raw.get("note_vi", "")),
            note_en=str(raw.get("note_en", "")),
        )


# ---------------------------------------------------------------------------
# Persistence (atomic writes inside roaming_dir / local_dir)
# ---------------------------------------------------------------------------


def guard_config_file() -> Path:
    return roaming_dir() / "disk_guard.json"


def guard_history_file() -> Path:
    return local_dir() / "guard_history.json"


def load_guard_config() -> DiskGuardConfig:
    path = guard_config_file()
    if not path.is_file():
        return DiskGuardConfig()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return DiskGuardConfig.from_dict(data)
    except Exception as exc:
        _log.warning("Failed to load disk_guard.json: %s", exc)
        return DiskGuardConfig()


def save_guard_config(config: DiskGuardConfig) -> bool:
    target = guard_config_file()
    tmp = target.parent / f".disk_guard.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        ensure(roaming_dir())
        tmp.write_text(
            json.dumps(config.as_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(target)
        return True
    except OSError as exc:
        _log.warning("Failed to save disk_guard.json: %s", exc)
        tmp.unlink(missing_ok=True)
        return False


def load_guard_history(limit: int = 20) -> list[GuardEvent]:
    path = guard_history_file()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    events: list[GuardEvent] = []
    for item in raw:
        ev = GuardEvent.from_dict(item)
        if ev is not None:
            events.append(ev)
    events.sort(key=lambda e: e.ts, reverse=True)
    return events[: max(1, limit)]


def _append_guard_history(event: GuardEvent) -> None:
    target = guard_history_file()
    tmp = target.parent / f".guard_history.{os.getpid()}.{threading.get_ident()}.tmp"
    existing = load_guard_history(limit=MAX_HISTORY_EVENTS)
    combined = [event, *existing][:MAX_HISTORY_EVENTS]
    try:
        ensure(local_dir())
        tmp.write_text(
            json.dumps([e.as_dict() for e in combined], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(target)
    except OSError as exc:
        _log.warning("Failed to write guard_history.json: %s", exc)
        tmp.unlink(missing_ok=True)


def _last_cleaned_ts() -> float:
    disk_ts = 0.0
    for ev in load_guard_history(limit=20):
        if ev.action == "cleaned":
            disk_ts = ev.ts
            break
    mem_ts = _last_cleaned_mem.get(str(guard_history_file()), 0.0)
    return max(disk_ts, mem_ts)


def _record_cleaned_ts(ts: float) -> None:
    _last_cleaned_mem[str(guard_history_file())] = ts


def _extract_clean_totals(report_data: Mapping[str, Any]) -> tuple[int, int]:
    """Read reclaimed bytes & deleted file counts from a cleaner.run_clean report.

    ``report.build_report`` emits ``reclaimed_total`` and per-target ``files_deleted``
    under ``per_target`` (never top-level ``reclaimed_bytes`` / ``files_deleted``).
    Falls back to legacy keys only when the canonical fields are absent.
    """
    if "reclaimed_total" in report_data:
        reclaimed = int(report_data.get("reclaimed_total", 0) or 0)
    else:
        reclaimed = int(report_data.get("reclaimed_bytes", 0) or 0)

    per_target = report_data.get("per_target")
    if isinstance(per_target, Mapping):
        files = sum(
            int(row.get("files_deleted", 0) or 0)
            for row in per_target.values()
            if isinstance(row, Mapping)
        )
    else:
        files = int(report_data.get("files_deleted", 0) or 0)
    return max(0, reclaimed), max(0, files)


# ---------------------------------------------------------------------------
# Pressure Evaluation
# ---------------------------------------------------------------------------


def evaluate_pressure(
    config: DiskGuardConfig | None = None,
    *,
    volumes_override: Sequence[Volume] | None = None,
) -> tuple[str, list[VolumePressure]]:
    """Measure live free-space pressure across watched fixed volumes."""
    cfg = config or load_guard_config()
    vols = list(volumes_override) if volumes_override is not None else fixed_volumes()
    watched = {v.upper() for v in cfg.watch_volumes}
    if watched:
        vols = [v for v in vols if v.letter.upper() in watched]

    crit_bytes = int(cfg.critical_free_gb * GIB)
    warn_bytes = int(cfg.warn_free_gb * GIB)
    warn_pct = max(cfg.critical_free_pct * 2, 10)

    out: list[VolumePressure] = []
    overall = "ok"
    for vol in vols:
        is_crit = vol.free <= crit_bytes or vol.free_pct <= cfg.critical_free_pct
        is_warn = (not is_crit) and (vol.free <= warn_bytes or vol.free_pct <= warn_pct)
        status = "critical" if is_crit else ("warning" if is_warn else "ok")
        if status == "critical":
            overall = "critical"
        elif status == "warning" and overall == "ok":
            overall = "warning"

        # Compute bytes needed to clear BOTH the GB warning floor and percentage warning floor
        target_floor = max(warn_bytes, int(vol.total * (warn_pct / 100.0)))
        shortfall = max(0, target_floor - vol.free) if status != "ok" else 0

        out.append(
            VolumePressure(
                letter=vol.letter.upper(),
                root=vol.root,
                display_name=vol.display_name,
                total_bytes=vol.total,
                free_bytes=vol.free,
                free_gb=vol.free / GIB,
                free_pct=vol.free_pct,
                status=status,
                shortfall_bytes=shortfall,
            )
        )
    return overall, out


# ---------------------------------------------------------------------------
# Emergency / Automated Execution Engine
# ---------------------------------------------------------------------------


def _fmt_mb(num_bytes: int) -> str:
    mb = num_bytes / (1024 * 1024)
    return f"{mb / 1024:.2f} GB" if mb >= 1024 else f"{mb:.1f} MB"


def run_guard_check(
    config: DiskGuardConfig | None = None,
    *,
    trigger: str = "auto",
    force: bool = False,
    dry_run: bool = False,
    volumes_override: Sequence[Volume] | None = None,
    agent_analyzer_kwargs: dict[str, Any] | None = None,
) -> GuardEvent:
    """Evaluate disk pressure and run SAFE emergency cleanup if critically low.

    - ``dry_run=True`` simulates both SAFE catalogue targets and safe AI bloat
      and NEVER deletes a single file.
    - ``force=False`` triggers ONLY when at least one watched volume is in
      ``critical`` pressure AND ``cooldown_min`` has elapsed since last clean.
    """
    now = time.time()
    cfg = config or load_guard_config()

    if not _guard_run_lock.acquire(blocking=False):
        return GuardEvent(
            ts=now,
            trigger=trigger,
            action="skipped_busy",
            pressured_volumes=(),
            reclaimed_bytes=0,
            safe_targets_reclaimed=0,
            agent_bloat_reclaimed=0,
            files_deleted=0,
            note_vi="Một tiến trình bảo vệ dung lượng khác đang chạy.",
            note_en="Another disk guard run is already in progress.",
        )

    try:
        overall, pressures = evaluate_pressure(cfg, volumes_override=volumes_override)
        critical = [p for p in pressures if p.status == "critical"]
        warning = [p for p in pressures if p.status == "warning"]

        if not force and not dry_run and not critical:
            return GuardEvent(
                ts=now,
                trigger=trigger,
                action="noop_healthy",
                pressured_volumes=tuple(p.letter for p in warning),
                reclaimed_bytes=0,
                safe_targets_reclaimed=0,
                agent_bloat_reclaimed=0,
                files_deleted=0,
                note_vi="Dung lượng trống các ổ đang theo dõi vẫn an toàn.",
                note_en="Watched volumes remain above the critical free-space floor.",
            )

        if not force and not dry_run:
            last_ts = _last_cleaned_ts()
            if last_ts > 0 and (now - last_ts) < cfg.cooldown_min * 60:
                remain_min = max(1, int((cfg.cooldown_min * 60 - (now - last_ts)) // 60))
                return GuardEvent(
                    ts=now,
                    trigger=trigger,
                    action="noop_cooldown",
                    pressured_volumes=tuple(p.letter for p in critical),
                    reclaimed_bytes=0,
                    safe_targets_reclaimed=0,
                    agent_bloat_reclaimed=0,
                    files_deleted=0,
                    note_vi=(
                        f"Đang trong thời gian nghỉ giữa hai lần tự dọn (còn ~{remain_min} phút)."
                    ),
                    note_en=(
                        f"Cooldown active between automatic cleans (~{remain_min} min remaining)."
                    ),
                )

        target_vols = critical or warning or pressures
        if not target_vols:
            no_vol_ev = GuardEvent(
                ts=now,
                trigger=trigger,
                action="dry_run" if dry_run else "noop_healthy",
                pressured_volumes=(),
                reclaimed_bytes=0,
                safe_targets_reclaimed=0,
                agent_bloat_reclaimed=0,
                files_deleted=0,
                note_vi="Không có ổ đĩa nào trong danh sách theo dõi đang được gắn trên máy.",
                note_en="None of the watched volumes are currently mounted.",
            )
            if dry_run:
                _append_guard_history(no_vol_ev)
            return no_vol_ev

        vol_letters = tuple(p.letter for p in target_vols)
        free_before = {p.letter: p.free_bytes for p in target_vols}

        safe_reclaimed = 0
        agent_reclaimed = 0
        files_deleted = 0
        reclaimed_by_vol: dict[str, int] = {ltr: 0 for ltr in vol_letters}
        base_settings = load_settings()

        # Tier 1: Strictly SAFE-tier catalogue targets on pressured volumes.
        # Put recycle_bin LAST so emptying Recycle Bin flushes anything SAFE
        # RecycleDelete targets (e.g. crash_dumps, vscode_logs) just recycled!
        if cfg.clean_safe_targets:
            safe_rows = [
                t for t in schedulable()
                if t.risk is Risk.SAFE and not t.standalone and t.id != "recycle_bin"
            ]
            safe_ids = [t.id for t in safe_rows]
            if cfg.include_recycle_bin and any(t.id == "recycle_bin" for t in schedulable()):
                safe_ids.append("recycle_bin")
            if safe_ids:
                scoped_settings = base_settings.patched({"volume_ids": list(vol_letters)})
                plan = build_plan(safe_ids, settings=scoped_settings, allow_dangerous=False)
                if dry_run:
                    safe_reclaimed += plan.est_total
                    files_deleted += sum(item.files for item in plan.runnable)
                    for item in plan.runnable:
                        item_paths = getattr(item, "paths", ()) or ()
                        item_vols = {
                            volume_letter(p).upper()
                            for p in item_paths
                            if isinstance(p, str) and volume_letter(p)
                        }
                        matched_vols = [v for v in vol_letters if v in item_vols]
                        if len(matched_vols) == 1:
                            reclaimed_by_vol[matched_vols[0]] += int(
                                getattr(item, "est_bytes", 0) or 0
                            )
                        elif len(vol_letters) == 1:
                            reclaimed_by_vol[vol_letters[0]] += int(
                                getattr(item, "est_bytes", 0) or 0
                            )
                else:
                    report_data = run_clean(plan, new_job(), write=True)
                    rep_bytes, rep_files = _extract_clean_totals(report_data)
                    safe_reclaimed += rep_bytes
                    files_deleted += rep_files

        # Tier 2: Strictly safe_clean AI agent generated bloat (keeps active sessions & .md)
        if cfg.clean_agent_bloat:
            akw = dict(agent_analyzer_kwargs or {})
            akw.setdefault("min_size_bytes", 256 * 1024)
            akw.setdefault("volume_filter", vol_letters)
            akw.setdefault("settings", base_settings)
            eff_vols = _normalize_vol_filter(akw.get("volume_filter"))
            akw["volume_filter"] = eff_vols
            if _needs_project_scope(eff_vols, akw):
                if akw.get("scope") is None:
                    akw["scope"] = "all"
                if akw.get("scope") == "all":
                    akw.setdefault("budget_s", NON_PROFILE_AGENT_BUDGET_S)
            elif akw.get("scope") is None:
                akw["scope"] = "agents"
            analysis = agent_analyzer.analyze_agent_artifacts(**akw)
            safe_agent_items = [
                item for item in analysis.items
                if item.recommendation == "safe_clean"
                and item.kind in ("generated_bloat", "temp_cache")
                and not item.is_active
                and not item.is_protected
            ]
            if safe_agent_items:
                if dry_run:
                    agent_reclaimed += sum(it.size for it in safe_agent_items)
                    files_deleted += sum(it.files for it in safe_agent_items)
                    for it in safe_agent_items:
                        v = it.volume.upper() if it.volume else (
                            "/" if it.path.startswith("/") else ""
                        )
                        if v in reclaimed_by_vol:
                            reclaimed_by_vol[v] += it.size
                        elif len(vol_letters) == 1:
                            reclaimed_by_vol[vol_letters[0]] += it.size
                else:
                    by_id = {it.node_id: it for it in safe_agent_items}
                    store = agent_analyzer.AgentPlanStore()
                    ap = agent_analyzer.plan_agent_clean(
                        by_id,
                        list(by_id.keys()),
                        delete_mode="hard",
                        settings=base_settings,
                        store=store,
                    )
                    out = agent_analyzer.execute_agent_clean(ap.token, store=store)
                    agent_reclaimed += out.reclaimed_bytes
                    files_deleted += out.files_deleted

        total_reclaimed = safe_reclaimed + agent_reclaimed
        if dry_run:
            free_after = {
                p.letter: p.free_bytes + reclaimed_by_vol.get(p.letter, 0)
                for p in target_vols
            }
            note_vi = (
                f"Mô phỏng giải cứu ({', '.join(vol_letters) or 'ALL'}): dự kiến thu hồi "
                f"{_fmt_mb(total_reclaimed)} (An toàn: {_fmt_mb(safe_reclaimed)}, "
                f"AI bloat: {_fmt_mb(agent_reclaimed)})."
            )
            note_en = (
                f"Dry-run rescue ({', '.join(vol_letters) or 'ALL'}): est. "
                f"{_fmt_mb(total_reclaimed)} reclaimable (SAFE: {_fmt_mb(safe_reclaimed)}, "
                f"AI bloat: {_fmt_mb(agent_reclaimed)})."
            )
            event = GuardEvent(
                ts=now,
                trigger=trigger,
                action="dry_run",
                pressured_volumes=vol_letters,
                reclaimed_bytes=total_reclaimed,
                safe_targets_reclaimed=safe_reclaimed,
                agent_bloat_reclaimed=agent_reclaimed,
                files_deleted=files_deleted,
                free_before=free_before,
                free_after=free_after,
                note_vi=note_vi,
                note_en=note_en,
            )
            _append_guard_history(event)
            return event

        free_after = (
            {p.letter: p.free_bytes for p in target_vols}
            if volumes_override is not None
            else {p.letter: free_space(p.root) for p in target_vols}
        )
        note_vi = (
            f"Đã giải cứu {', '.join(vol_letters) or 'ALL'}: thu hồi {_fmt_mb(total_reclaimed)} "
            f"(An toàn: {_fmt_mb(safe_reclaimed)}, AI bloat: {_fmt_mb(agent_reclaimed)})."
        )
        note_en = (
            f"Rescued {', '.join(vol_letters) or 'ALL'}: reclaimed {_fmt_mb(total_reclaimed)} "
            f"(SAFE: {_fmt_mb(safe_reclaimed)}, AI bloat: {_fmt_mb(agent_reclaimed)})."
        )
        event = GuardEvent(
            ts=now,
            trigger=trigger,
            action="cleaned",
            pressured_volumes=vol_letters,
            reclaimed_bytes=total_reclaimed,
            safe_targets_reclaimed=safe_reclaimed,
            agent_bloat_reclaimed=agent_reclaimed,
            files_deleted=files_deleted,
            free_before=free_before,
            free_after=free_after,
            note_vi=note_vi,
            note_en=note_en,
        )
        _record_cleaned_ts(now)
        _append_guard_history(event)
        _log.info(
            "disk_guard cleaned: trigger=%s vols=%s reclaimed=%d (safe=%d, agent=%d)",
            trigger,
            vol_letters,
            total_reclaimed,
            safe_reclaimed,
            agent_reclaimed,
        )

        if cfg.notify and total_reclaimed > 0:
            schedule.show_toast("Disk CleanUp — Disk Guard", note_vi)

        return event
    except Exception as exc:
        _log.exception("disk_guard failed")
        err_ev = GuardEvent(
            ts=now,
            trigger=trigger,
            action="error",
            pressured_volumes=(),
            reclaimed_bytes=0,
            safe_targets_reclaimed=0,
            agent_bloat_reclaimed=0,
            files_deleted=0,
            note_vi=f"Lỗi bảo vệ dung lượng: {type(exc).__name__}",
            note_en=f"Disk guard error: {type(exc).__name__}",
        )
        _append_guard_history(err_ev)
        return err_ev
    finally:
        _guard_run_lock.release()


# ---------------------------------------------------------------------------
# In-App Background Watchdog Thread
# ---------------------------------------------------------------------------


class DiskGuardWatchdog:
    """Lightweight daemon thread monitoring disk pressure while the app runs."""

    def __init__(
        self,
        *,
        is_busy: Callable[[], bool] | None = None,
        poll_cap_s: float = 60.0,
    ) -> None:
        self._is_busy = is_busy
        self._poll_cap_s = max(1.0, poll_cap_s)
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_check_ts: float | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def last_check_ts(self) -> float | None:
        return self._last_check_ts

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="adc-disk-guard",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = load_guard_config()
            if not cfg.enabled:
                return
            self._last_check_ts = time.time()
            busy = False
            if self._is_busy is not None:
                with contextlib.suppress(Exception):
                    busy = bool(self._is_busy())
            if not busy:
                overall, _pressures = evaluate_pressure(cfg)
                if overall == "critical":
                    run_guard_check(cfg, trigger="auto", force=False, dry_run=False)
            interval = min(self._poll_cap_s, max(5.0, cfg.check_interval_min * 60.0))
            if self._stop_event.wait(interval):
                return


def get_guard_status(
    *,
    watchdog: DiskGuardWatchdog | None = None,
    volumes_override: Sequence[Volume] | None = None,
) -> dict[str, Any]:
    """Assemble complete live snapshot for the Disk Guard UI & bridge."""
    cfg = load_guard_config()
    overall, pressures = evaluate_pressure(cfg, volumes_override=volumes_override)
    history = load_guard_history(limit=10)
    last_clean_ts = _last_cleaned_ts()
    cooldown_remaining_s = 0
    if last_clean_ts > 0:
        elapsed = time.time() - last_clean_ts
        rem = cfg.cooldown_min * 60 - elapsed
        if rem > 0:
            cooldown_remaining_s = int(rem)
    os_task = schedule.get_guard_task_status()
    return {
        "config": cfg.as_dict(),
        "overall": overall,
        "pressures": [p.as_dict() for p in pressures],
        "watchdog_running": watchdog.running if watchdog is not None else False,
        "last_check_ts": watchdog.last_check_ts if watchdog is not None else None,
        "cooldown_remaining_s": cooldown_remaining_s,
        "os_task": os_task,
        "history": [ev.as_dict() for ev in history],
    }


def update_guard_config(
    raw_config: object,
    *,
    watchdog: DiskGuardWatchdog | None = None,
) -> dict[str, Any]:
    """Validate, persist, sync OS repeating task, and start/stop in-app watchdog."""
    cfg = DiskGuardConfig.from_dict(raw_config)
    persisted = save_guard_config(cfg)

    task_error: str | None = None
    if cfg.enabled and cfg.register_os_task:
        _installed, task_error = schedule.sync_guard_task(
            enabled=True, interval_min=cfg.check_interval_min
        )
    else:
        _installed, task_error = schedule.sync_guard_task(enabled=False)

    if watchdog is not None:
        if cfg.enabled:
            watchdog.start()
        else:
            watchdog.stop()

    status = get_guard_status(watchdog=watchdog)
    status["persisted"] = persisted
    if task_error:
        status["os_task"]["error"] = task_error
    return status


def run_guard_cli(*, dry_run: bool = False) -> int:
    """Headless entrypoint for ``--guard-once`` / ``--guard-dry-run`` CLI modes."""
    cfg = load_guard_config()
    if not dry_run and not cfg.enabled:
        _log.info("guard cli skipped: Disk Guard is disabled in disk_guard.json")
        return 0
    event = run_guard_check(
        cfg,
        trigger="dry_run" if dry_run else "cli",
        force=dry_run,
        dry_run=dry_run,
    )
    _log.info("guard cli finished: action=%s reclaimed=%d", event.action, event.reclaimed_bytes)
    return 1 if event.action == "error" else 0


def run_guard_daemon(
    *,
    stop_event: threading.Event | None = None,
    poll_cap_s: float = 60.0,
    max_ticks: int | None = None,
    use_mutex: bool = True,
) -> int:
    """Single-instance headless Disk Guard loop (used by non-Admin HKCU Run persistence)."""
    mutex_handle: int | None = None
    if use_mutex and sys.platform == "win32" and win.IS_WINDOWS:
        try:
            mutex_handle, we_are_first = win.create_single_instance_mutex(GUARD_DAEMON_MUTEX)
        except OSError as exc:
            _log.warning("guard daemon could not create mutex: %s", exc)
        else:
            if not we_are_first:
                if mutex_handle is not None:
                    win.close_handle(mutex_handle)
                _log.info("guard daemon already running; exiting duplicate instance")
                return 0

    stopper = stop_event or threading.Event()
    cap = max(1.0, poll_cap_s)
    ticks = 0
    try:
        while not stopper.is_set():
            cfg = load_guard_config()
            if not cfg.enabled:
                _log.info("guard daemon exiting: Disk Guard is disabled in disk_guard.json")
                return 0
            overall, _pressures = evaluate_pressure(cfg)
            if overall == "critical":
                run_guard_check(cfg, trigger="daemon", force=False, dry_run=False)
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                return 0
            interval = min(cap, max(5.0, cfg.check_interval_min * 60.0))
            if stopper.wait(interval):
                return 0
    except KeyboardInterrupt:
        _log.info("guard daemon interrupted; stopping cleanly")
        return 0
    finally:
        if mutex_handle is not None:
            win.close_handle(mutex_handle)
    return 0


def run_guard_daemon_cli() -> int:
    """CLI entrypoint for ``--guard-daemon``."""
    return run_guard_daemon()
