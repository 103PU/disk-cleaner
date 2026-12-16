"""Task Scheduler integration over COM (docs/02-SPEC.md 6.5 & docs/03-PLAN.md P5).

Creates, updates, queries and removes the Disk CleanUp automated maintenance task
using the Windows Task Scheduler 2.0 COM API (Schedule.Service) without shelling
out to schtasks.exe.

Key Invariants:
1. SAFE-tier only: Unattended runs MUST NEVER include CAUTION or DANGEROUS targets.
   Attempting to schedule any non-safe target or preset raises NonSafeTargetError.
2. Headless execution: Scheduled runs execute with `--headless`, write JSON audit
   reports, and display Windows toast notifications on completion.
3. Threshold gating: When configured with a free space threshold, the headless
   runner evaluates drive space and skips cleaning if free space is sufficient.
4. Clean uninstall: The task can be cleanly removed via schedule_delete() or installer.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar, Final

from .audit import get as get_logger
from .cleaner import new_job, run_clean
from .cleaner import plan as build_plan
from .paths import install_dir, roaming_dir
from .settings import load as load_settings
from .targets import Risk, Target, find, schedulable
from .volumes import fixed_volumes

_log = get_logger("schedule")

TASK_NAME: Final[str] = "DiskCleanUp_AutoClean"
GUARD_TASK_NAME: Final[str] = "DiskCleanUp_DiskGuard"
TASK_FOLDER: Final[str] = "\\"
HKCU_RUN_SUBKEY: Final[str] = r"Software\Microsoft\Windows\CurrentVersion\Run"
TASK_DESCRIPTION: Final[str] = (
    "Disk CleanUp automated maintenance task. Periodically cleans safe temporary "
    "caches to reclaim disk space."
)
GUARD_TASK_DESCRIPTION: Final[str] = (
    "Disk CleanUp anti-0MB disk guard. Checks watched volume free space at short "
    "intervals and runs safe emergency cleanup only when critically low."
)


class NonSafeTargetError(ValueError):
    """Raised when a non-safe target or preset is submitted for scheduled execution.

    docs/03-PLAN.md:223: test_schedule_rejects_non_safe_targets -- adding a CAUTION
    or DANGEROUS target to an unattended schedule must raise.
    """


class Frequency(str, Enum):
    DAILY = "daily"
    WEEKLY = "weekly"
    THRESHOLD = "threshold"


# Bitmask flags for Weekly triggers in Windows Task Scheduler:
# Sunday=1, Monday=2, Tuesday=4, Wednesday=8, Thursday=16, Friday=32, Saturday=64
DAYS_OF_WEEK_MAP: Final[dict[int, int]] = {
    0: 1,   # Sun
    1: 2,   # Mon
    2: 4,   # Tue
    3: 8,   # Wed
    4: 16,  # Thu
    5: 32,  # Fri
    6: 64,  # Sat
}


@dataclass(frozen=True)
class ScheduleConfig:
    """Configuration for automated cleaning."""

    enabled: bool = False
    frequency: str = "daily"
    time_of_day: str = "09:00"
    days_of_week: tuple[int, ...] = (1,)  # Monday default (1)
    threshold_pct: int = 15
    preset: str = "safe"
    targets: tuple[str, ...] = ()
    notify: bool = True

    FIELDS: ClassVar[tuple[str, ...]] = (
        "enabled",
        "frequency",
        "time_of_day",
        "days_of_week",
        "threshold_pct",
        "preset",
        "targets",
        "notify",
    )

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "frequency": self.frequency,
            "time_of_day": self.time_of_day,
            "days_of_week": list(self.days_of_week),
            "threshold_pct": self.threshold_pct,
            "preset": self.preset,
            "targets": list(self.targets),
            "notify": self.notify,
        }

    @classmethod
    def from_dict(cls, raw: object) -> ScheduleConfig:
        if not isinstance(raw, dict):
            return cls()

        enabled = raw.get("enabled") is True
        freq = str(raw.get("frequency", "daily")).lower()
        if freq not in ("daily", "weekly", "threshold"):
            freq = "daily"

        time_str = str(raw.get("time_of_day", "09:00")).strip()
        if not _is_valid_time(time_str):
            time_str = "09:00"

        days_raw = raw.get("days_of_week")
        days: list[int] = []
        if isinstance(days_raw, list | tuple):
            for d in days_raw:
                if isinstance(d, int) and 0 <= d <= 6:
                    days.append(d)
        if not days:
            days = [1]  # Monday

        try:
            thresh = int(raw.get("threshold_pct", 15))
            thresh = max(1, min(90, thresh))
        except (TypeError, ValueError):
            thresh = 15

        preset = str(raw.get("preset", "safe")).strip().lower()
        if preset != "safe":
            preset = "safe"

        targets_raw = raw.get("targets")
        target_list: list[str] = []
        if isinstance(targets_raw, list | tuple):
            for t in targets_raw:
                if isinstance(t, str) and t.strip():
                    target_list.append(t.strip())

        notify = raw.get("notify") is not False

        return cls(
            enabled=enabled,
            frequency=freq,
            time_of_day=time_str,
            days_of_week=tuple(sorted(set(days))),
            threshold_pct=thresh,
            preset=preset,
            targets=tuple(target_list),
            notify=notify,
        )


@dataclass(frozen=True)
class ScheduleStatus:
    """Live status of the schedule combining config and Task Scheduler service state."""

    enabled: bool
    frequency: str
    time_of_day: str
    days_of_week: tuple[int, ...]
    threshold_pct: int
    preset: str
    targets: tuple[str, ...]
    notify: bool
    installed: bool
    task_name: str
    state: str
    last_run_time: str | None
    next_run_time: str | None
    last_result: int | None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "frequency": self.frequency,
            "time_of_day": self.time_of_day,
            "days_of_week": list(self.days_of_week),
            "threshold_pct": self.threshold_pct,
            "preset": self.preset,
            "targets": list(self.targets),
            "notify": self.notify,
            "installed": self.installed,
            "task_name": self.task_name,
            "state": self.state,
            "last_run_time": self.last_run_time,
            "next_run_time": self.next_run_time,
            "last_result": self.last_result,
            "error": self.error,
        }


def _is_valid_time(s: str) -> bool:
    try:
        parts = s.split(":")
        if len(parts) != 2:
            return False
        h, m = int(parts[0]), int(parts[1])
        return 0 <= h <= 23 and 0 <= m <= 59
    except (ValueError, TypeError):
        return False


def schedule_file() -> Path:
    return roaming_dir() / "schedule.json"


def load_config() -> ScheduleConfig:
    path = schedule_file()
    if not path.is_file():
        return ScheduleConfig()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return ScheduleConfig.from_dict(data)
    except Exception as e:
        _log.warning("Failed to load schedule.json: %s", e)
        return ScheduleConfig()


def save_config(config: ScheduleConfig) -> None:
    path = schedule_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".schedule.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(json.dumps(config.as_dict(), indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def validate_scheduled_targets(target_ids: Sequence[str]) -> tuple[Target, ...]:
    """Validate that every target is in the SAFE tier and schedulable unattended.

    SPEC 6.5 & PLAN P5:
    Attempting to schedule any non-SAFE or standalone target MUST raise NonSafeTargetError.
    """
    valid_map = {t.id: t for t in schedulable()}
    resolved: list[Target] = []
    for tid in target_ids:
        target = find(tid)
        if target is None:
            raise NonSafeTargetError(f"Unknown target id {tid!r}")
        if target.risk is not Risk.SAFE:
            raise NonSafeTargetError(
                f"Target {tid!r} has risk tier {target.risk.value.upper()!r}; "
                "only SAFE tier targets may be scheduled unattended (SPEC 6.5)."
            )
        if target.standalone:
            raise NonSafeTargetError(
                f"Target {tid!r} is a standalone operation and cannot be run unattended."
            )
        resolved.append(valid_map[tid])
    return tuple(resolved)


# ---------------------------------------------------------------------------
# Task Scheduler 2.0 COM Interface via pythonnet (Schedule.Service)
# ---------------------------------------------------------------------------

class TaskSchedulerClient:
    """Wrapper for Schedule.Service COM interface."""

    def __init__(self) -> None:
        self._connected = False
        self._service: Any = None
        self._root_folder: Any = None

    def connect(self) -> None:
        if self._connected:
            return
        if sys.platform != "win32":
            raise RuntimeError("Task Scheduler COM is only available on Windows")

        try:
            __import__("clr")
            sys_mod = __import__("System")
            refl_mod = __import__("System.Reflection", fromlist=["BindingFlags"])
        except ImportError as exc:
            raise RuntimeError(
                "pythonnet/clr is not available; Windows Task Scheduler COM cannot be used"
            ) from exc
        Activator = sys_mod.Activator
        Type = sys_mod.Type
        bf = refl_mod.BindingFlags
        self._BindingFlags = bf
        service_type = Type.GetTypeFromProgID("Schedule.Service")
        if service_type is None:
            raise RuntimeError("Schedule.Service COM class is not registered on this system")
        self._service = Activator.CreateInstance(service_type)
        service_type.InvokeMember("Connect", bf.InvokeMethod, None, self._service, None)
        self._root_folder = service_type.InvokeMember(
            "GetFolder", bf.InvokeMethod, None, self._service, [TASK_FOLDER]
        )
        self._connected = True

    def get_task(self, name: str = TASK_NAME) -> Any | None:
        self.connect()
        try:
            return self._root_folder.GetType().InvokeMember(
                "GetTask", self._BindingFlags.InvokeMethod, None, self._root_folder, [name]
            )
        except Exception:
            return None

    def delete_task(self, name: str = TASK_NAME) -> bool:
        self.connect()
        try:
            self._root_folder.GetType().InvokeMember(
                "DeleteTask", self._BindingFlags.InvokeMethod, None, self._root_folder, [name, 0]
            )
            return True
        except Exception as e:
            _log.info("Task %s deletion returned: %s", name, e)
            return False

    def run_task(self, name: str = TASK_NAME) -> bool:
        task = self.get_task(name)
        if task is None:
            return False
        try:
            task.GetType().InvokeMember(
                "Run", self._BindingFlags.InvokeMethod, None, task, [None]
            )
            return True
        except Exception as e:
            _log.error("Failed to run task %s: %s", name, e)
            return False

    def register_task(
        self,
        config: ScheduleConfig,
        name: str = TASK_NAME,
    ) -> Any:
        self.connect()
        bf = self._BindingFlags

        # New Task definition
        task_def = self._service.GetType().InvokeMember(
            "NewTask", bf.InvokeMethod, None, self._service, [0]
        )

        # Registration Info
        reg_info = task_def.GetType().InvokeMember(
            "RegistrationInfo", bf.GetProperty, None, task_def, None
        )
        reg_info.GetType().InvokeMember(
            "Description", bf.SetProperty, None, reg_info, [TASK_DESCRIPTION]
        )
        reg_info.GetType().InvokeMember(
            "Author", bf.SetProperty, None, reg_info, ["Disk CleanUp"]
        )

        # Triggers
        triggers = task_def.GetType().InvokeMember(
            "Triggers", bf.GetProperty, None, task_def, None
        )

        today_str = datetime.now().strftime("%Y-%m-%d")
        start_boundary = f"{today_str}T{config.time_of_day}:00"

        if config.frequency == Frequency.WEEKLY.value:
            # TASK_TRIGGER_WEEKLY = 3
            trig = triggers.GetType().InvokeMember("Create", bf.InvokeMethod, None, triggers, [3])
            trig.GetType().InvokeMember(
                "StartBoundary", bf.SetProperty, None, trig, [start_boundary]
            )
            trig.GetType().InvokeMember("WeeksInterval", bf.SetProperty, None, trig, [1])
            # DaysOfWeek bitmask
            mask = 0
            for d in config.days_of_week:
                mask |= DAYS_OF_WEEK_MAP.get(d, 0)
            if mask == 0:
                mask = 2  # Monday default
            trig.GetType().InvokeMember("DaysOfWeek", bf.SetProperty, None, trig, [mask])
        else:
            # Daily or Threshold: TASK_TRIGGER_DAILY = 2
            trig = triggers.GetType().InvokeMember("Create", bf.InvokeMethod, None, triggers, [2])
            trig.GetType().InvokeMember(
                "StartBoundary", bf.SetProperty, None, trig, [start_boundary]
            )
            trig.GetType().InvokeMember("DaysInterval", bf.SetProperty, None, trig, [1])
            if config.frequency == Frequency.THRESHOLD.value:
                # Poll every 30 minutes across the day so threshold mode actually
                # catches sudden low-disk spikes instead of waiting until tomorrow.
                rep = trig.GetType().InvokeMember("Repetition", bf.GetProperty, None, trig, None)
                rep.GetType().InvokeMember("Interval", bf.SetProperty, None, rep, ["PT30M"])
                rep.GetType().InvokeMember("Duration", bf.SetProperty, None, rep, ["P1D"])

        # Action: execute adc with --headless
        actions = task_def.GetType().InvokeMember(
            "Actions", bf.GetProperty, None, task_def, None
        )
        # TASK_ACTION_EXEC = 0
        exec_action = actions.GetType().InvokeMember(
            "Create", bf.InvokeMethod, None, actions, [0]
        )

        exe_path, args = _build_execution_command(config)
        exec_action.GetType().InvokeMember(
            "Path", bf.SetProperty, None, exec_action, [exe_path]
        )
        exec_action.GetType().InvokeMember(
            "Arguments", bf.SetProperty, None, exec_action, [args]
        )

        # Settings
        settings = task_def.GetType().InvokeMember(
            "Settings", bf.GetProperty, None, task_def, None
        )
        settings.GetType().InvokeMember(
            "DisallowStartIfOnBatteries", bf.SetProperty, None, settings, [False]
        )
        settings.GetType().InvokeMember(
            "StopIfGoingOnBatteries", bf.SetProperty, None, settings, [False]
        )
        settings.GetType().InvokeMember(
            "ExecutionTimeLimit", bf.SetProperty, None, settings, ["PT2H"]
        )
        settings.GetType().InvokeMember(
            "AllowDemandStart", bf.SetProperty, None, settings, [True]
        )
        settings.GetType().InvokeMember(
            "StartWhenAvailable", bf.SetProperty, None, settings, [True]
        )

        # Principal: run with current interactive user token at lowest privilege (LUA = 0)
        # so standard non-Admin users do not require elevation when Task Scheduler permits LUA.
        with contextlib.suppress(Exception):
            principal = task_def.GetType().InvokeMember(
                "Principal", bf.GetProperty, None, task_def, None
            )
            principal.GetType().InvokeMember("LogonType", bf.SetProperty, None, principal, [3])
            principal.GetType().InvokeMember("RunLevel", bf.SetProperty, None, principal, [0])

        # Register: TASK_CREATE_OR_UPDATE = 6, TASK_LOGON_INTERACTIVE_TOKEN = 3
        return self._root_folder.GetType().InvokeMember(
            "RegisterTaskDefinition",
            bf.InvokeMethod,
            None,
            self._root_folder,
            [name, task_def, 6, None, None, 3, None],
        )

    def register_guard_task(
        self,
        interval_min: int = 15,
        name: str = GUARD_TASK_NAME,
    ) -> Any:
        """Register repeating Disk Guard task (--guard-once) to prevent 0 MB choke."""
        self.connect()
        bf = self._BindingFlags
        clamped = max(5, min(180, int(interval_min)))

        task_def = self._service.GetType().InvokeMember(
            "NewTask", bf.InvokeMethod, None, self._service, [0]
        )
        reg_info = task_def.GetType().InvokeMember(
            "RegistrationInfo", bf.GetProperty, None, task_def, None
        )
        reg_info.GetType().InvokeMember(
            "Description", bf.SetProperty, None, reg_info, [GUARD_TASK_DESCRIPTION]
        )
        reg_info.GetType().InvokeMember(
            "Author", bf.SetProperty, None, reg_info, ["Disk CleanUp"]
        )

        triggers = task_def.GetType().InvokeMember(
            "Triggers", bf.GetProperty, None, task_def, None
        )
        start_boundary = (datetime.now() + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%S")
        # TASK_TRIGGER_DAILY = 2 with indefinite-day repetition every N minutes
        trig = triggers.GetType().InvokeMember("Create", bf.InvokeMethod, None, triggers, [2])
        trig.GetType().InvokeMember(
            "StartBoundary", bf.SetProperty, None, trig, [start_boundary]
        )
        trig.GetType().InvokeMember("DaysInterval", bf.SetProperty, None, trig, [1])
        rep = trig.GetType().InvokeMember("Repetition", bf.GetProperty, None, trig, None)
        rep.GetType().InvokeMember("Interval", bf.SetProperty, None, rep, [f"PT{clamped}M"])
        rep.GetType().InvokeMember("Duration", bf.SetProperty, None, rep, ["P1D"])

        actions = task_def.GetType().InvokeMember(
            "Actions", bf.GetProperty, None, task_def, None
        )
        exec_action = actions.GetType().InvokeMember(
            "Create", bf.InvokeMethod, None, actions, [0]
        )
        exe_path, args = _build_guard_command()
        exec_action.GetType().InvokeMember("Path", bf.SetProperty, None, exec_action, [exe_path])
        exec_action.GetType().InvokeMember("Arguments", bf.SetProperty, None, exec_action, [args])
        exec_action.GetType().InvokeMember(
            "WorkingDirectory", bf.SetProperty, None, exec_action, [str(install_dir())]
        )

        settings = task_def.GetType().InvokeMember(
            "Settings", bf.GetProperty, None, task_def, None
        )
        settings.GetType().InvokeMember(
            "DisallowStartIfOnBatteries", bf.SetProperty, None, settings, [False]
        )
        settings.GetType().InvokeMember(
            "StopIfGoingOnBatteries", bf.SetProperty, None, settings, [False]
        )
        settings.GetType().InvokeMember(
            "ExecutionTimeLimit", bf.SetProperty, None, settings, ["PT30M"]
        )
        settings.GetType().InvokeMember(
            "AllowDemandStart", bf.SetProperty, None, settings, [True]
        )
        settings.GetType().InvokeMember(
            "StartWhenAvailable", bf.SetProperty, None, settings, [True]
        )
        # TASK_INSTANCES_IGNORE_NEW = 2: avoid stacking overlapping guard runs
        settings.GetType().InvokeMember(
            "MultipleInstances", bf.SetProperty, None, settings, [2]
        )

        # Principal: interactive token + least privilege (TASK_RUNLEVEL_LUA = 0)
        with contextlib.suppress(Exception):
            principal = task_def.GetType().InvokeMember(
                "Principal", bf.GetProperty, None, task_def, None
            )
            principal.GetType().InvokeMember("LogonType", bf.SetProperty, None, principal, [3])
            principal.GetType().InvokeMember("RunLevel", bf.SetProperty, None, principal, [0])

        return self._root_folder.GetType().InvokeMember(
            "RegisterTaskDefinition",
            bf.InvokeMethod,
            None,
            self._root_folder,
            [name, task_def, 6, None, None, 3, None],
        )


def _data_dir_arg_fragment() -> str:
    raw = os.environ.get("ADC_DATA_DIR", "").strip()
    if not raw:
        return ""
    resolved = os.path.abspath(raw).replace('"', "")
    # Avoid trailing backslash escaping the closing quote in Windows CommandLineToArgvW.
    if resolved.endswith("\\"):
        resolved = f"{resolved}."
    return f' --data-dir "{resolved}"'


def _build_guard_command() -> tuple[str, str]:
    """Construct (executable_path, arguments) for the anti-0MB guard task."""
    data_arg = _data_dir_arg_fragment()
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve()), f"--guard-once{data_arg}"
    return sys.executable, f"-m adc --guard-once{data_arg}"


def _build_guard_daemon_command() -> str:
    """Construct command line for per-user HKCU Run non-Admin Disk Guard daemon."""
    data_arg = _data_dir_arg_fragment()
    if getattr(sys, "frozen", False):
        exe = str(Path(sys.executable).resolve())
        return f'"{exe}" --guard-daemon{data_arg}'
    py_exe = Path(sys.executable)
    pythonw = py_exe.with_name("pythonw.exe")
    chosen = str(pythonw) if pythonw.is_file() else str(py_exe)
    return f'"{chosen}" -m adc --guard-daemon{data_arg}'


def _get_hkcu_guard_run(
    name: str = GUARD_TASK_NAME,
    *,
    subkey: str = HKCU_RUN_SUBKEY,
) -> str | None:
    """Read the non-Admin per-user HKCU Startup Run command for Disk Guard, if present."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            val, _kind = winreg.QueryValueEx(key, name)
            return val if isinstance(val, str) and val.strip() else None
    except OSError:
        return None


def _set_hkcu_guard_run(
    name: str = GUARD_TASK_NAME,
    *,
    subkey: str = HKCU_RUN_SUBKEY,
) -> str:
    """Register non-Admin per-user HKCU Startup Run persistence for Disk Guard."""
    if sys.platform != "win32":
        raise RuntimeError("HKCU Run persistence is only available on Windows")
    import winreg

    cmd = _build_guard_daemon_command()
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, cmd)
    return cmd


def _delete_hkcu_guard_run(
    name: str = GUARD_TASK_NAME,
    *,
    subkey: str = HKCU_RUN_SUBKEY,
) -> bool:
    """Remove the non-Admin per-user HKCU Startup Run entry for Disk Guard."""
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name)
            return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        _log.debug("Could not delete HKCU Run value %s: %s", name, exc)
        return False


def _build_execution_command(config: ScheduleConfig) -> tuple[str, str]:
    """Construct (executable_path, arguments) for the unattended task."""
    args_list = ["--headless", "--preset=safe"]
    if config.frequency == Frequency.THRESHOLD.value or config.threshold_pct:
        args_list.append(f"--threshold-pct={config.threshold_pct}")

    if config.targets:
        args_list.append(f"--targets={','.join(config.targets)}")

    data_arg = _data_dir_arg_fragment()
    if getattr(sys, "frozen", False):
        exe_path = str(Path(sys.executable).resolve())
        return exe_path, f"{' '.join(args_list)}{data_arg}"

    # In development mode, invoke python -m adc
    return sys.executable, f"-m adc {' '.join(args_list)}{data_arg}"


# Singleton COM client for process lifetime
_client: TaskSchedulerClient | None = None


def get_client() -> TaskSchedulerClient:
    global _client
    if _client is None:
        _client = TaskSchedulerClient()
    return _client


# ---------------------------------------------------------------------------
# Public Engine API
# ---------------------------------------------------------------------------

def get_schedule_status() -> ScheduleStatus:
    """Return live status of the scheduled maintenance task."""
    config = load_config()
    installed = False
    state_str = "not_configured"
    last_run: str | None = None
    next_run: str | None = None
    last_result: int | None = None
    err: str | None = None

    if sys.platform == "win32":
        try:
            client = get_client()
            task = client.get_task(TASK_NAME)
            if task is not None:
                installed = True
                bf = client._BindingFlags
                raw_enabled = task.GetType().InvokeMember(
                    "Enabled", bf.GetProperty, None, task, None
                )
                raw_state = task.GetType().InvokeMember(
                    "State", bf.GetProperty, None, task, None
                )
                raw_last_run = task.GetType().InvokeMember(
                    "LastRunTime", bf.GetProperty, None, task, None
                )
                raw_next_run = task.GetType().InvokeMember(
                    "NextRunTime", bf.GetProperty, None, task, None
                )
                raw_last_result = task.GetType().InvokeMember(
                    "LastTaskResult", bf.GetProperty, None, task, None
                )

                # State mapping: 0=Unknown, 1=Disabled, 2=Queued, 3=Ready, 4=Running
                state_map = {1: "disabled", 2: "queued", 3: "ready", 4: "running"}
                state_str = state_map.get(raw_state, "unknown")
                if not raw_enabled:
                    state_str = "disabled"

                last_run_str = str(raw_last_run) if raw_last_run is not None else None
                next_run_str = str(raw_next_run) if raw_next_run is not None else None

                # Windows default sentinel 1999-11-30 means "never run"
                if last_run_str and "1999" not in last_run_str:
                    last_run = last_run_str
                if next_run_str and "1999" not in next_run_str:
                    next_run = next_run_str

                last_result = int(raw_last_result) if raw_last_result is not None else None
        except Exception as e:
            _log.info("Could not read live Task Scheduler state: %s", e)
            err = str(e)

    return ScheduleStatus(
        enabled=config.enabled and (installed or sys.platform != "win32"),
        frequency=config.frequency,
        time_of_day=config.time_of_day,
        days_of_week=config.days_of_week,
        threshold_pct=config.threshold_pct,
        preset=config.preset,
        targets=config.targets,
        notify=config.notify,
        installed=installed,
        task_name=TASK_NAME,
        state=state_str,
        last_run_time=last_run,
        next_run_time=next_run,
        last_result=last_result,
        error=err,
    )


def set_schedule(config: ScheduleConfig) -> ScheduleStatus:
    """Register or update the scheduled task with strictly validated safe targets."""
    # 1. Enforce safety invariants
    if config.targets:
        validate_scheduled_targets(config.targets)
    if config.preset != "safe":
        raise NonSafeTargetError(
            f"Preset {config.preset!r} cannot be scheduled; only 'safe' preset allowed."
        )

    # 2. Persist configuration
    save_config(config)

    # 3. Apply to Windows Task Scheduler if enabled
    if sys.platform == "win32":
        client = get_client()
        if config.enabled:
            client.register_task(config, TASK_NAME)
            _log.info(
                "Registered scheduled task %s (%s at %s)",
                TASK_NAME,
                config.frequency,
                config.time_of_day,
            )
        else:
            client.delete_task(TASK_NAME)
            _log.info("Removed scheduled task %s because schedule was disabled", TASK_NAME)

    return get_schedule_status()


def delete_schedule() -> ScheduleStatus:
    """Delete the scheduled task and mark configuration disabled."""
    config = load_config()
    new_config = ScheduleConfig(
        enabled=False,
        frequency=config.frequency,
        time_of_day=config.time_of_day,
        days_of_week=config.days_of_week,
        threshold_pct=config.threshold_pct,
        preset="safe",
        targets=config.targets,
        notify=config.notify,
    )
    save_config(new_config)

    if sys.platform == "win32":
        try:
            get_client().delete_task(TASK_NAME)
            _log.info("Deleted scheduled task %s", TASK_NAME)
        except Exception as e:
            _log.warning("Failed to delete scheduled task %s: %s", TASK_NAME, e)

    return get_schedule_status()


def run_schedule_now() -> bool:
    """Trigger the scheduled task immediately."""
    if sys.platform == "win32":
        try:
            client = get_client()
            if client.run_task(TASK_NAME):
                return True
        except Exception as exc:
            _log.warning("Task Scheduler trigger unavailable; running headless in-process: %s", exc)

    # Fallback to in-process execution if task trigger not available
    config = load_config()
    code = run_headless(
        preset=config.preset,
        threshold_pct=None,  # Manual trigger ignores threshold
        target_ids=config.targets if config.targets else None,
    )
    return code == 0


# ---------------------------------------------------------------------------
# Toast Notification
# ---------------------------------------------------------------------------

def show_toast(title: str, message: str) -> None:
    """Show balloon toast notification via Windows Forms NotifyIcon."""
    if sys.platform != "win32":
        return
    try:
        clr = __import__("clr")
        clr.AddReference("System.Windows.Forms")
        clr.AddReference("System.Drawing")
        forms = __import__("System.Windows.Forms", fromlist=["NotifyIcon", "ToolTipIcon"])
        drawing = __import__("System.Drawing", fromlist=["SystemIcons"])
        NotifyIcon = forms.NotifyIcon
        ToolTipIcon = forms.ToolTipIcon
        SystemIcons = drawing.SystemIcons

        notify = NotifyIcon()
        notify.Icon = SystemIcons.Information
        notify.Visible = True
        notify.ShowBalloonTip(5000, title, message, ToolTipIcon.Info)

        def _cleanup() -> None:
            try:
                notify.Visible = False
                notify.Dispose()
            except Exception:  # noqa: S110
                pass

        threading.Timer(6.0, _cleanup).start()
    except Exception as e:
        _log.warning("Could not show toast notification: %s", e)


# ---------------------------------------------------------------------------
# Headless Execution Runner (--headless)
# ---------------------------------------------------------------------------

def run_headless(
    preset: str = "safe",
    threshold_pct: int | None = None,
    target_ids: Sequence[str] | None = None,
) -> int:
    """Unattended cleanup worker called by __main__.py on --headless invocation."""
    _log.info(
        "Starting unattended headless cleanup: preset=%s threshold=%s targets=%s",
        preset,
        threshold_pct,
        target_ids,
    )

    # 1. Evaluate threshold if requested
    if threshold_pct is not None and threshold_pct > 0:
        vols = fixed_volumes()
        # If no volume has free space percentage below threshold, skip
        needs_clean = any(v.free_pct < threshold_pct for v in vols)
        if not needs_clean:
            _log.info(
                "All fixed volumes have free space >= %d%%; skipping automated cleanup.",
                threshold_pct,
            )
            return 0

    # 2. Select and validate targets
    if target_ids:
        sched_targets = validate_scheduled_targets(target_ids)
        ids = [t.id for t in sched_targets]
    else:
        if preset != "safe":
            raise NonSafeTargetError(
                f"Preset {preset!r} is not permitted in unattended cleanup; only 'safe' allowed."
            )
        ids = [t.id for t in schedulable()]

    _log.info("Running unattended cleanup over %d safe targets", len(ids))

    # 3. Dry-run plan and execute
    settings = load_settings()
    plan = build_plan(ids, settings=settings, allow_dangerous=False)
    job = new_job()

    report_data = run_clean(plan, job, write=True)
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

    _log.info("Unattended cleanup complete: reclaimed %d bytes, deleted %d files", reclaimed, files)

    # 4. Display Toast notification
    config = load_config()
    if config.notify:
        mb = reclaimed / (1024 * 1024)
        size_str = f"{mb / 1024:.2f} GB" if mb >= 1024 else f"{mb:.1f} MB"

        title = "Disk CleanUp"
        msg = f"Đã tự động thu hồi {size_str} từ {files:,} tệp."
        show_toast(title, msg)

    return 0


# ---------------------------------------------------------------------------
# Anti-0MB Disk Guard Task Helpers
# ---------------------------------------------------------------------------

def get_guard_task_status() -> dict[str, Any]:
    """Query OS persistence for Disk Guard (Task Scheduler COM or non-Admin HKCU Run)."""
    info: dict[str, Any] = {
        "installed": False,
        "task_name": GUARD_TASK_NAME,
        "backend": "none",
        "state": "not_configured",
        "last_run_time": None,
        "next_run_time": None,
        "command": None,
        "error": None,
    }
    if sys.platform != "win32":
        return info

    com_error: str | None = None
    try:
        client = get_client()
        task = client.get_task(GUARD_TASK_NAME)
        if task is not None:
            bf = client._BindingFlags
            raw_enabled = task.GetType().InvokeMember("Enabled", bf.GetProperty, None, task, None)
            raw_state = task.GetType().InvokeMember("State", bf.GetProperty, None, task, None)
            raw_last = task.GetType().InvokeMember("LastRunTime", bf.GetProperty, None, task, None)
            raw_next = task.GetType().InvokeMember("NextRunTime", bf.GetProperty, None, task, None)
            state_map = {1: "disabled", 2: "queued", 3: "ready", 4: "running"}
            state_str = state_map.get(raw_state, "unknown")
            if not raw_enabled:
                state_str = "disabled"
            last_str = str(raw_last) if raw_last is not None else None
            next_str = str(raw_next) if raw_next is not None else None
            info["installed"] = True
            info["backend"] = "task_scheduler"
            info["state"] = state_str
            info["last_run_time"] = last_str if (last_str and "1999" not in last_str) else None
            info["next_run_time"] = next_str if (next_str and "1999" not in next_str) else None
            return info
    except Exception as exc:
        _log.info("Could not read guard task state via COM: %s", exc)
        com_error = str(exc)

    # Check non-Admin HKCU Startup Run fallback (--guard-daemon)
    run_cmd = _get_hkcu_guard_run(GUARD_TASK_NAME)
    if run_cmd:
        info["installed"] = True
        info["backend"] = "hkcu_run"
        info["state"] = "ready"
        info["command"] = run_cmd
        info["error"] = None
        return info

    info["error"] = com_error
    return info


def sync_guard_task(*, enabled: bool, interval_min: int = 15) -> tuple[bool, str | None]:
    """Register or remove OS-level Disk Guard persistence.

    Tries Windows Task Scheduler COM first; when unavailable (e.g. non-Admin
    Access Denied or missing ``pythonnet``/``clr``), automatically falls back to
    per-user ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run`` launching
    the single-instance ``--guard-daemon`` without requiring UAC.
    """
    if sys.platform != "win32":
        return False, None

    if not enabled:
        with contextlib.suppress(Exception):
            get_client().delete_task(GUARD_TASK_NAME)
        _delete_hkcu_guard_run(GUARD_TASK_NAME)
        return False, None

    try:
        client = get_client()
        client.register_guard_task(interval_min=interval_min, name=GUARD_TASK_NAME)
        _delete_hkcu_guard_run(GUARD_TASK_NAME)
        _log.info(
            "Registered repeating guard task %s via Task Scheduler COM (every %d min)",
            GUARD_TASK_NAME,
            interval_min,
        )
        return True, None
    except Exception as com_exc:
        _log.info(
            "Task Scheduler COM registration unavailable for %s (%s); "
            "falling back to non-Admin HKCU Run persistence",
            GUARD_TASK_NAME,
            com_exc,
        )
        try:
            cmd = _set_hkcu_guard_run(GUARD_TASK_NAME)
            _log.info(
                "Registered non-Admin HKCU Run Disk Guard persistence %s: %s",
                GUARD_TASK_NAME,
                cmd,
            )
            return True, None
        except Exception as reg_exc:
            _log.warning(
                "Could not sync guard persistence %s via COM (%s) or HKCU Run (%s)",
                GUARD_TASK_NAME,
                com_exc,
                reg_exc,
            )
            return False, f"{com_exc}; HKCU Run fallback failed: {reg_exc}"

