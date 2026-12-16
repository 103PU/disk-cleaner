"""Tests for Anti-0MB Disk Guard Automation, Watchdog, CLI, and Task Repetition."""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from adc import __main__ as cli_main
from adc.engine import automation, schedule
from adc.engine.automation import (
    GIB,
    DiskGuardConfig,
    DiskGuardWatchdog,
    evaluate_pressure,
    load_guard_config,
    load_guard_history,
    run_guard_check,
    save_guard_config,
)
from adc.engine.targets import Risk
from adc.engine.volumes import Volume


def _vol(letter: str, *, total_gb: float = 100.0, free_gb: float = 50.0) -> Volume:
    return Volume(
        root=f"{letter}:\\",
        letter=letter,
        label=f"Disk{letter}",
        filesystem="NTFS",
        total=int(total_gb * GIB),
        free=int(free_gb * GIB),
    )


def test_guard_config_roundtrip_and_clamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path))

    cfg = DiskGuardConfig(
        enabled=True,
        watch_volumes=("C", "E"),
        warn_free_gb=8.0,
        critical_free_gb=2.5,
        critical_free_pct=6,
        check_interval_min=10,
        cooldown_min=45,
        clean_safe_targets=True,
        clean_agent_bloat=True,
        include_recycle_bin=False,
        notify=False,
        register_os_task=False,
    )
    assert save_guard_config(cfg) is True
    loaded = load_guard_config()
    assert loaded == cfg

    # Hostile / malformed input clamping (critical_free_gb cannot exceed warn_free_gb)
    bad = DiskGuardConfig.from_dict(
        {
            "enabled": "yes",  # must be strictly True
            "watch_volumes": ["c:", "E:\\", "invalid", 123],
            "warn_free_gb": 3.0,
            "critical_free_gb": 10.0,  # > warn -> clamped to 3.0
            "critical_free_pct": 999,  # clamped to 50
            "check_interval_min": 1,  # clamped to 5
            "cooldown_min": -5,  # clamped to 5
        }
    )
    assert bad.enabled is False
    assert bad.watch_volumes == ("C", "E")
    assert bad.warn_free_gb == 3.0
    assert bad.critical_free_gb == 3.0
    assert bad.critical_free_pct == 50
    assert bad.check_interval_min == 5
    assert bad.cooldown_min == 5


def test_evaluate_pressure_ok_warning_and_critical() -> None:
    cfg = DiskGuardConfig(
        watch_volumes=("C", "E"),
        warn_free_gb=5.0,
        critical_free_gb=2.0,
        critical_free_pct=5,
    )

    overall_ok, p_ok = evaluate_pressure(
        cfg,
        volumes_override=[_vol("C", total_gb=100, free_gb=20), _vol("E", total_gb=100, free_gb=30)],
    )
    assert overall_ok == "ok"
    assert all(p.status == "ok" and p.shortfall_bytes == 0 for p in p_ok)

    # 3.5 GB on 50 GB = 7% (> 5% critical_pct, > 2 GB critical_gb, <= 5 GB warn_gb -> warning)
    overall_warn, p_warn = evaluate_pressure(
        cfg,
        volumes_override=[
            _vol("C", total_gb=50, free_gb=3.5),
            _vol("E", total_gb=100, free_gb=30),
        ],
    )
    assert overall_warn == "warning"
    assert p_warn[0].status == "warning"
    assert p_warn[0].shortfall_bytes == int(1.5 * GIB)

    # Critical by absolute GB
    overall_crit, p_crit = evaluate_pressure(
        cfg, volumes_override=[_vol("C", total_gb=100, free_gb=1.2)]
    )
    assert overall_crit == "critical"
    assert p_crit[0].status == "critical"

    # Critical by percentage even if > 2 GB on a large drive (e.g. 4 GB free on 200 GB = 2%)
    overall_pct, p_pct = evaluate_pressure(
        cfg, volumes_override=[_vol("C", total_gb=200, free_gb=4.0)]
    )
    assert overall_pct == "critical"
    assert p_pct[0].status == "critical"


def test_guard_check_noop_when_healthy_writes_no_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path))
    cfg = DiskGuardConfig(enabled=True, watch_volumes=("C",), critical_free_gb=2.0)

    ev = run_guard_check(
        cfg,
        volumes_override=[_vol("C", total_gb=100, free_gb=25.0)],
    )
    assert ev.action == "noop_healthy"
    assert ev.reclaimed_bytes == 0
    assert not automation.guard_history_file().exists()


def test_guard_triggers_safe_only_and_cleans_safe_agent_bloat_with_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When critical: cleans ONLY SAFE targets + idle safe AI bloat, preserves active & .md,
    and respects cooldown on the immediate next check."""
    data_dir = tmp_path / "adc-data"
    monkeypatch.setenv("ADC_DATA_DIR", str(data_dir))

    # Build a fake home with:
    # 1. Idle Antigravity .system_generated bloat (safe_clean -> MUST be cleaned)
    # 2. Human plan.md next to it (MUST survive!)
    # 3. Fresh active session written 1 min ago (MUST survive!)
    fake_home = tmp_path / "home"
    idle_sid = "11111111-1111-1111-1111-111111111111"
    active_sid = "22222222-2222-2222-2222-222222222222"

    brain_base = fake_home / ".gemini" / "antigravity-cli" / "brain"
    idle_log = brain_base / idle_sid / ".system_generated" / "logs" / "big.log"
    idle_log.parent.mkdir(parents=True)
    idle_log.write_bytes(b"a" * 350_000)
    old_ts = time.time() - 7200
    os.utime(idle_log, (old_ts, old_ts))
    os.utime(idle_log.parent, (old_ts, old_ts))
    os.utime(idle_log.parent.parent, (old_ts, old_ts))

    plan_md = brain_base / idle_sid / "plan.md"
    plan_md.write_text("# Keep me forever", encoding="utf-8")
    os.utime(plan_md, (old_ts, old_ts))

    active_log = brain_base / active_sid / ".system_generated" / "logs" / "live.log"
    active_log.parent.mkdir(parents=True)
    active_log.write_bytes(b"b" * 350_000)  # written right now -> active!

    # Capture target ids passed to build_plan -> verify strictly SAFE only & no recycle_bin
    seen_target_ids: list[str] = []
    seen_allow_dangerous: list[bool] = []

    def fake_build_plan(ids, settings=None, allow_dangerous=False):
        seen_target_ids.extend(ids)
        seen_allow_dangerous.append(allow_dangerous)
        fake_plan = MagicMock()
        fake_plan.est_total = 500_000
        fake_plan.runnable = [MagicMock(files=5)]
        return fake_plan

    monkeypatch.setattr(automation, "build_plan", fake_build_plan)
    # Use the REAL report.build_report() schema (reclaimed_total + per_target[*].files_deleted)
    monkeypatch.setattr(
        automation,
        "run_clean",
        lambda plan, job, write=True: {
            "reclaimed_total": 500_000,
            "per_target": {
                "user_temp": {"files_deleted": 3, "reclaimed": 300_000},
                "chrome_caches": {"files_deleted": 2, "reclaimed": 200_000},
            },
        },
    )
    monkeypatch.setattr(schedule, "show_toast", lambda title, msg: None)

    vol_letter = str(tmp_path.drive).rstrip(":").upper() or "E"
    cfg = DiskGuardConfig(
        enabled=True,
        watch_volumes=(vol_letter,),
        warn_free_gb=5.0,
        critical_free_gb=2.0,
        cooldown_min=30,
        clean_safe_targets=True,
        clean_agent_bloat=True,
        include_recycle_bin=False,
        notify=True,
    )

    # 1. Dry-run first: estimates reclaim WITHOUT deleting idle_log!
    dry = run_guard_check(
        cfg,
        trigger="dry_run",
        force=True,
        dry_run=True,
        volumes_override=[_vol(vol_letter, total_gb=100, free_gb=1.0)],
        agent_analyzer_kwargs={
            "home_override": str(fake_home),
            "local_appdata_override": "",
            "roaming_appdata_override": "",
            "min_size_bytes": 1024,
        },
    )
    assert dry.action == "dry_run"
    assert dry.safe_targets_reclaimed == 500_000
    assert dry.agent_bloat_reclaimed >= 350_000
    assert idle_log.exists()  # dry-run NEVER deletes!

    # 2. Live trigger on critical volume!
    seen_target_ids.clear()
    seen_allow_dangerous.clear()
    ev = run_guard_check(
        cfg,
        trigger="auto",
        force=False,
        dry_run=False,
        volumes_override=[_vol(vol_letter, total_gb=100, free_gb=1.0)],
        agent_analyzer_kwargs={
            "home_override": str(fake_home),
            "local_appdata_override": "",
            "roaming_appdata_override": "",
            "min_size_bytes": 1024,
        },
    )
    assert ev.action == "cleaned"
    assert ev.safe_targets_reclaimed == 500_000
    assert ev.agent_bloat_reclaimed >= 350_000
    assert ev.files_deleted >= 6
    assert ev.reclaimed_bytes == ev.safe_targets_reclaimed + ev.agent_bloat_reclaimed
    assert seen_allow_dangerous == [False]
    assert "recycle_bin" not in seen_target_ids
    # Every single scheduled target is guaranteed SAFE
    from adc.engine import targets as cat

    for tid in seen_target_ids:
        assert cat.by_id(tid).risk is Risk.SAFE

    # Idle generated bloat deleted, human plan.md & active session preserved!
    assert not idle_log.exists()
    assert plan_md.exists()
    assert active_log.exists()

    # 3. Immediate second automatic check is suppressed by cooldown
    ev2 = run_guard_check(
        cfg,
        trigger="auto",
        force=False,
        dry_run=False,
        volumes_override=[_vol(vol_letter, total_gb=100, free_gb=1.0)],
    )
    assert ev2.action == "noop_cooldown"
    assert len(load_guard_history()) >= 2


def test_watchdog_respects_busy_and_stops_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path))
    save_guard_config(DiskGuardConfig(enabled=True, check_interval_min=5))

    triggered: list[str] = []
    monkeypatch.setattr(
        automation,
        "evaluate_pressure",
        lambda cfg: ("critical", []),
    )
    monkeypatch.setattr(
        automation,
        "run_guard_check",
        lambda cfg, **kw: triggered.append("fired"),
    )

    # While busy=True, watchdog must NOT fire cleanup
    wd = DiskGuardWatchdog(is_busy=lambda: True, poll_cap_s=1.0)
    wd.start()
    time.sleep(0.15)
    assert wd.running is True
    assert triggered == []
    wd.stop()
    assert wd.running is False


def test_cli_guard_flags_route_to_automation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli_main, "_attach_console_if_needed", lambda: None)
    monkeypatch.setattr(cli_main.audit, "setup", lambda *a, **kw: tmp_path / "adc-test.log")
    monkeypatch.setattr(cli_main.audit, "install_excepthooks", lambda *a, **kw: None)

    calls: list[bool] = []

    def fake_cli(*, dry_run: bool = False) -> int:
        calls.append(dry_run)
        return 0

    monkeypatch.setattr(automation, "run_guard_cli", fake_cli)

    assert cli_main.main(["--guard-once"]) == 0
    assert cli_main.main(["--guard-dry-run"]) == 0
    assert calls == [False, True]


def test_schedule_threshold_mode_sets_repetition_interval() -> None:
    """Verify threshold schedule attaches PT30M repetition instead of once-per-day only."""
    client = schedule.TaskSchedulerClient()
    client._connected = True
    bf = MagicMock()
    client._BindingFlags = bf

    rep_obj = MagicMock()
    trig_obj = MagicMock()

    def trig_invoke(name, flags, binder, target, args):
        if name == "Repetition":
            return rep_obj
        return MagicMock()

    trig_obj.GetType.return_value.InvokeMember.side_effect = trig_invoke

    triggers_obj = MagicMock()
    triggers_obj.GetType.return_value.InvokeMember.return_value = trig_obj

    task_def = MagicMock()

    def task_invoke(name, flags, binder, target, args):
        if name == "Triggers":
            return triggers_obj
        return MagicMock()

    task_def.GetType.return_value.InvokeMember.side_effect = task_invoke

    client._service = MagicMock()
    client._service.GetType.return_value.InvokeMember.return_value = task_def
    client._root_folder = MagicMock()

    cfg = schedule.ScheduleConfig(enabled=True, frequency="threshold", threshold_pct=15)
    client.register_task(cfg)

    rep_calls = [call.args for call in rep_obj.GetType.return_value.InvokeMember.call_args_list]
    assert any(c[0] == "Interval" and c[4] == ["PT30M"] for c in rep_calls)
    assert any(c[0] == "Duration" and c[4] == ["P1D"] for c in rep_calls)

    # Also test register_guard_task(interval_min=10) -> PT10M repetition
    rep_obj.reset_mock()
    client.register_guard_task(interval_min=10)
    guard_rep_calls = [
        call.args for call in rep_obj.GetType.return_value.InvokeMember.call_args_list
    ]
    assert any(c[0] == "Interval" and c[4] == ["PT10M"] for c in guard_rep_calls)


def test_pressure_shortfall_on_pct_critical_and_missing_watched_drive() -> None:
    """Pct-triggered critical has non-zero shortfall, and missing watched drive never cleans C:."""
    cfg = DiskGuardConfig(
        watch_volumes=("C",),
        warn_free_gb=5.0,
        critical_free_gb=2.0,
        critical_free_pct=5,
    )
    # 5.18 GB free on 138.68 GB = 3.73% -> critical by pct even though > 5 GB warn_free_gb!
    overall, pressures = evaluate_pressure(
        cfg, volumes_override=[_vol("C", total_gb=138.68, free_gb=5.18)]
    )
    assert overall == "critical"
    assert len(pressures) == 1
    assert pressures[0].status == "critical"
    assert pressures[0].shortfall_bytes > 0

    # Watching only unmounted drive D: must NOT fall back to C:
    cfg_d = DiskGuardConfig(watch_volumes=("D",), warn_free_gb=5.0, critical_free_gb=2.0)
    overall_d, pressures_d = evaluate_pressure(
        cfg_d, volumes_override=[_vol("C", total_gb=100, free_gb=0.5)]
    )
    assert overall_d == "ok"
    assert pressures_d == []


def test_recycle_bin_runs_last_and_disabled_cli_skips_and_enospc_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify recycle_bin runs last, disabled CLI skips, and cooldown survives ENOSPC."""
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path))

    # 1. Disabled Disk Guard -> run_guard_cli(dry_run=False) skips without calling run_guard_check
    save_guard_config(DiskGuardConfig(enabled=False))
    called: list[str] = []
    monkeypatch.setattr(automation, "run_guard_check", lambda *a, **kw: called.append("ran"))
    assert automation.run_guard_cli(dry_run=False) == 0
    assert called == []

    # 2. Verify --data-dir CLI propagation & _build_guard_command includes --data-dir
    exe, args = schedule._build_guard_command()
    assert "--guard-once" in args
    assert "--data-dir" in args
    assert str(tmp_path) in args

    # 3. Verify recycle_bin is ordered LAST in Tier 1 safe_ids & ENOSPC history write keeps cooldown
    monkeypatch.undo()
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path))

    captured_ids: list[str] = []

    def fake_plan(ids, settings=None, allow_dangerous=False):
        captured_ids.clear()
        captured_ids.extend(ids)
        p = MagicMock()
        p.est_total = 0
        p.runnable = []
        return p

    monkeypatch.setattr(automation, "build_plan", fake_plan)
    monkeypatch.setattr(
        automation,
        "run_clean",
        lambda plan, job, write=True: {"reclaimed_total": 123_456, "per_target": {}},
    )
    monkeypatch.setattr(schedule, "show_toast", lambda title, msg: None)
    # Simulate 0-MB ENOSPC failure when writing guard_history.json!
    monkeypatch.setattr(automation, "_append_guard_history", lambda _ev: None)

    cfg = DiskGuardConfig(
        enabled=True,
        watch_volumes=("C",),
        critical_free_gb=2.0,
        cooldown_min=30,
        clean_safe_targets=True,
        clean_agent_bloat=False,
        include_recycle_bin=True,
    )
    ev1 = run_guard_check(
        cfg,
        trigger="auto",
        force=False,
        dry_run=False,
        volumes_override=[_vol("C", total_gb=100, free_gb=0.2)],
    )
    assert ev1.action == "cleaned"
    assert ev1.safe_targets_reclaimed == 123_456
    assert captured_ids[-1] == "recycle_bin"

    # Even with guard_history.json unwritten (0 MB ENOSPC), in-memory cooldown still suppresses!
    ev2 = run_guard_check(
        cfg,
        trigger="auto",
        force=False,
        dry_run=False,
        volumes_override=[_vol("C", total_gb=100, free_gb=0.2)],
    )
    assert ev2.action == "noop_cooldown"


def test_guard_non_profile_volume_upgrades_agent_scope_to_all_and_cleans_workspace_bloat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pressured non-profile drives (e.g. E:) must upgrade Tier 2 scope to 'all' with
    a bounded budget so Track B scans project roots on that drive instead of 0 folders."""
    data_dir = tmp_path / "adc-data"
    monkeypatch.setenv("ADC_DATA_DIR", str(data_dir))

    vol_letter = str(tmp_path.drive).rstrip(":").upper() or "E"
    profile_vol = "C" if vol_letter != "C" else "D"

    # Build a workspace project on tmp_path's volume with surgical .agy/brain/.system_generated
    proj_root = tmp_path / "projects"
    repo = proj_root / "alpha-app"
    old_ts = time.time() - 7200
    sg_log = repo / ".agy" / "brain" / "sess-01" / ".system_generated" / "logs" / "step.log"
    sg_log.parent.mkdir(parents=True)
    sg_log.write_bytes(b"z" * 300_000)
    for p in (sg_log, sg_log.parent, sg_log.parent.parent):
        os.utime(p, (old_ts, old_ts))
    plan_md = repo / ".agy" / "brain" / "sess-01" / "plan.md"
    plan_md.write_text("# Important Architecture Notes\n", encoding="utf-8")
    os.utime(plan_md, (old_ts, old_ts))

    from adc.engine import agent_analyzer as aa

    monkeypatch.setattr(aa, "discover_project_roots", lambda: [str(proj_root)])
    monkeypatch.setattr(schedule, "show_toast", lambda title, msg: None)

    captured_calls: list[dict[str, object]] = []
    real_analyze = aa.analyze_agent_artifacts

    def spy_analyze(**kwargs):
        captured_calls.append(dict(kwargs))
        return real_analyze(**kwargs)

    monkeypatch.setattr(aa, "analyze_agent_artifacts", spy_analyze)

    # 1. Pressured drive == non-profile volume -> scope upgraded to 'all', budget_s == 20.0
    cfg_proj = DiskGuardConfig(
        enabled=True,
        watch_volumes=(vol_letter,),
        warn_free_gb=5.0,
        critical_free_gb=2.0,
        clean_safe_targets=False,
        clean_agent_bloat=True,
        notify=False,
    )
    ev = run_guard_check(
        cfg_proj,
        trigger="auto",
        force=True,
        dry_run=False,
        volumes_override=[_vol(vol_letter, total_gb=100, free_gb=0.5)],
        agent_analyzer_kwargs={
            "home_override": f"{profile_vol}:\\Users\\fake_user",
            "local_appdata_override": f"{profile_vol}:\\Users\\fake_user\\AppData\\Local",
            "roaming_appdata_override": f"{profile_vol}:\\Users\\fake_user\\AppData\\Roaming",
            "min_size_bytes": 1024,
        },
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["scope"] == "all"
    assert captured_calls[0]["budget_s"] == automation.NON_PROFILE_AGENT_BUDGET_S
    assert captured_calls[0]["volume_filter"] == (vol_letter,)
    assert ev.action == "cleaned"
    assert ev.agent_bloat_reclaimed >= 300_000
    assert not sg_log.exists()
    assert plan_md.exists()

    # 2. Pressured drive == profile volume only -> stays fast scope='agents' without 20s cap
    captured_calls.clear()
    cfg_profile = DiskGuardConfig(
        enabled=True,
        watch_volumes=(profile_vol,),
        warn_free_gb=5.0,
        critical_free_gb=2.0,
        clean_safe_targets=False,
        clean_agent_bloat=True,
        notify=False,
    )
    run_guard_check(
        cfg_profile,
        trigger="dry_run",
        force=True,
        dry_run=True,
        volumes_override=[_vol(profile_vol, total_gb=100, free_gb=0.5)],
        agent_analyzer_kwargs={
            "home_override": f"{profile_vol}:\\Users\\fake_user",
            "local_appdata_override": f"{profile_vol}:\\Users\\fake_user\\AppData\\Local",
            "roaming_appdata_override": f"{profile_vol}:\\Users\\fake_user\\AppData\\Roaming",
            "min_size_bytes": 1024,
        },
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["scope"] == "agents"
    assert "budget_s" not in captured_calls[0]

    # 3. Mixed volumes (profile + project drive) -> upgrades to scope='all' with budget_s=20.0
    captured_calls.clear()
    cfg_mixed = DiskGuardConfig(
        enabled=True,
        watch_volumes=(profile_vol, vol_letter),
        warn_free_gb=5.0,
        critical_free_gb=2.0,
        clean_safe_targets=False,
        clean_agent_bloat=True,
        notify=False,
    )
    run_guard_check(
        cfg_mixed,
        trigger="dry_run",
        force=True,
        dry_run=True,
        volumes_override=[
            _vol(profile_vol, total_gb=100, free_gb=0.5),
            _vol(vol_letter, total_gb=100, free_gb=0.5),
        ],
        agent_analyzer_kwargs={
            "home_override": f"{profile_vol}:\\Users\\fake_user",
            "local_appdata_override": f"{profile_vol}:\\Users\\fake_user\\AppData\\Local",
            "roaming_appdata_override": f"{profile_vol}:\\Users\\fake_user\\AppData\\Roaming",
            "min_size_bytes": 1024,
        },
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["scope"] == "all"
    assert captured_calls[0]["budget_s"] == automation.NON_PROFILE_AGENT_BUDGET_S

    # 4. Explicit caller scope/budget_s overrides are preserved, and generator volume_filter
    #    is materialized without exhausting it before analyze_agent_artifacts runs.
    captured_calls.clear()
    run_guard_check(
        cfg_proj,
        trigger="dry_run",
        force=True,
        dry_run=True,
        volumes_override=[_vol(vol_letter, total_gb=100, free_gb=0.5)],
        agent_analyzer_kwargs={
            "home_override": f"{profile_vol}:\\Users\\fake_user",
            "local_appdata_override": "",
            "roaming_appdata_override": "",
            "scope": "agents",
            "budget_s": 5.0,
            "volume_filter": (v for v in [vol_letter]),
            "min_size_bytes": 1024,
        },
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["scope"] == "agents"
    assert captured_calls[0]["budget_s"] == 5.0
    assert captured_calls[0]["volume_filter"] == (vol_letter,)

    # 5. Path home_override does NOT falsely upgrade profile volume to 'all',
    #    while string / colon-suffixed volume_filter ('e:') DOES normalize and upgrade.
    assert (
        automation._needs_project_scope(
            (profile_vol,),
            {
                "home_override": Path(f"{profile_vol}:\\Users\\fake_user"),
                "local_appdata_override": "",
                "roaming_appdata_override": "",
            },
        )
        is False
    )
    captured_calls.clear()
    run_guard_check(
        cfg_proj,
        trigger="dry_run",
        force=True,
        dry_run=True,
        volumes_override=[_vol(vol_letter, total_gb=100, free_gb=0.5)],
        agent_analyzer_kwargs={
            "home_override": Path(f"{profile_vol}:\\Users\\fake_user"),
            "local_appdata_override": "",
            "roaming_appdata_override": "",
            "scope": None,
            "volume_filter": f"{vol_letter.lower()}:",
            "min_size_bytes": 1024,
        },
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["scope"] == "all"
    assert captured_calls[0]["budget_s"] == automation.NON_PROFILE_AGENT_BUDGET_S
    assert captured_calls[0]["volume_filter"] == (vol_letter,)


def test_guard_unmounted_watched_volume_never_cleans_other_drives_on_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forcing dry-run or rescue when watch_volumes has no mounted drives must be a no-op."""
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path / "adc-data"))
    from adc.engine import agent_analyzer as aa

    tier1_called: list[object] = []
    tier2_called: list[object] = []
    monkeypatch.setattr(
        automation,
        "build_plan",
        lambda *a, **kw: tier1_called.append((a, kw)),
    )
    monkeypatch.setattr(
        aa,
        "analyze_agent_artifacts",
        lambda **kw: tier2_called.append(kw),
    )

    cfg = DiskGuardConfig(
        enabled=True,
        watch_volumes=("Z",),
        clean_safe_targets=True,
        clean_agent_bloat=True,
        notify=False,
    )
    only_c = [_vol("C", total_gb=100, free_gb=0.5)]

    dry_ev = run_guard_check(
        cfg, trigger="dry_run", force=True, dry_run=True, volumes_override=only_c
    )
    assert dry_ev.action == "dry_run"
    assert dry_ev.reclaimed_bytes == 0
    assert tier1_called == []
    assert tier2_called == []

    live_ev = run_guard_check(
        cfg, trigger="manual_rescue", force=True, dry_run=False, volumes_override=only_c
    )
    assert live_ev.action == "noop_healthy"
    assert live_ev.reclaimed_bytes == 0
    assert tier1_called == []
    assert tier2_called == []


def test_posix_root_volume_custom_drives_and_corrupt_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POSIX '/' volume, custom Windows drives (X:, M:), and corrupt guard_history.json."""
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path / "adc-data"))

    # 1. Config preserves POSIX '/' and custom Windows drive letters
    cfg_posix = DiskGuardConfig.from_dict({"enabled": True, "watch_volumes": ["/"]})
    assert cfg_posix.watch_volumes == ("/",)
    cfg_custom = DiskGuardConfig.from_dict({"enabled": True, "watch_volumes": ["x:", "m:\\"]})
    assert cfg_custom.watch_volumes == ("X", "M")

    # 2. _needs_project_scope handles POSIX '/' without false upgrade and custom drives cleanly
    assert (
        automation._needs_project_scope(
            ("/",),
            {
                "home_override": "/home/alice",
                "local_appdata_override": "",
                "roaming_appdata_override": "",
            },
        )
        is False
    )
    assert (
        automation._needs_project_scope(
            ("X",),
            {
                "home_override": "D:\\Users\\alice",
                "local_appdata_override": "",
                "roaming_appdata_override": "",
            },
        )
        is True
    )

    # 3. evaluate_pressure & dry-run attribution on POSIX root '/' with empty item.volume
    posix_vol = Volume(
        root="/",
        letter="/",
        label="",
        filesystem="ext4",
        total=int(100 * GIB),
        free=int(1.0 * GIB),
    )
    overall, pressures = evaluate_pressure(cfg_posix, volumes_override=[posix_vol])
    assert overall == "critical"
    assert len(pressures) == 1
    assert pressures[0].letter == "/"

    from adc.engine import agent_analyzer as aa

    fake_home = tmp_path / "posix_home"
    old_ts = time.time() - 7200
    codex_tmp = fake_home / ".codex" / ".tmp" / "dump.tmp"
    codex_tmp.parent.mkdir(parents=True)
    codex_tmp.write_bytes(b"p" * 200_000)
    os.utime(codex_tmp, (old_ts, old_ts))
    os.utime(codex_tmp.parent, (old_ts, old_ts))

    monkeypatch.setattr(aa.win, "IS_WINDOWS", False)
    monkeypatch.setattr(aa, "volume_letter", lambda _p: "")

    dry_posix = run_guard_check(
        DiskGuardConfig(
            enabled=True,
            watch_volumes=("/",),
            clean_safe_targets=False,
            clean_agent_bloat=True,
            notify=False,
        ),
        trigger="dry_run",
        force=True,
        dry_run=True,
        volumes_override=[posix_vol],
        agent_analyzer_kwargs={
            "home_override": str(fake_home),
            "local_appdata_override": "",
            "roaming_appdata_override": "",
            "min_size_bytes": 1024,
        },
    )
    assert dry_posix.action == "dry_run"
    assert dry_posix.agent_bloat_reclaimed >= 200_000
    assert dry_posix.free_after["/"] >= posix_vol.free + 200_000

    # 4. Corrupt guard_history.json entries never crash load_guard_history()
    hist_path = automation.guard_history_file()
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    hist_path.write_text(
        '[{"ts": "bad", "reclaimed_bytes": "NaN", "free_before": {"C": "oops"}}, '
        '{"ts": 1000, "trigger": "auto", "action": "cleaned", "reclaimed_bytes": 4096}]',
        encoding="utf-8",
    )
    events = load_guard_history(limit=10)
    assert len(events) == 2
    assert events[0].reclaimed_bytes == 4096
    assert events[1].reclaimed_bytes == 0


def test_guard_daemon_cli_mutex_disabled_and_critical_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify --guard-daemon CLI routing, single-instance mutex skip, disabled exit, and trigger."""
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path))

    # 1. CLI --guard-daemon routes to automation.run_guard_daemon_cli
    monkeypatch.setattr(cli_main, "_attach_console_if_needed", lambda: None)
    monkeypatch.setattr(cli_main.audit, "setup", lambda *a, **kw: tmp_path / "adc-test.log")
    monkeypatch.setattr(cli_main.audit, "install_excepthooks", lambda *a, **kw: None)
    cli_called: list[str] = []
    monkeypatch.setattr(automation, "run_guard_daemon_cli", lambda: (cli_called.append("ok"), 0)[1])
    assert cli_main.main(["--guard-daemon"]) == 0
    assert cli_called == ["ok"]

    # 2. Duplicate daemon instance exits immediately and closes mutex handle
    closed: list[int] = []
    monkeypatch.setattr(automation.win, "IS_WINDOWS", True)
    monkeypatch.setattr(
        automation.win, "create_single_instance_mutex", lambda _name: (777, False)
    )
    monkeypatch.setattr(automation.win, "close_handle", lambda h: (closed.append(h), True)[1])
    assert automation.run_guard_daemon(max_ticks=1, use_mutex=True) == 0
    assert closed == [777]

    # 3. Disabled config exits cleanly without evaluating pressure
    save_guard_config(DiskGuardConfig(enabled=False))
    eval_calls: list[str] = []
    monkeypatch.setattr(
        automation,
        "evaluate_pressure",
        lambda _cfg: (eval_calls.append("eval"), ("ok", []))[1],
    )
    assert automation.run_guard_daemon(max_ticks=1, use_mutex=False) == 0
    assert eval_calls == []

    # 4. Enabled + critical pressure triggers run_guard_check(trigger='daemon')
    save_guard_config(DiskGuardConfig(enabled=True, check_interval_min=5))
    triggers: list[str] = []
    monkeypatch.setattr(automation, "evaluate_pressure", lambda _cfg: ("critical", []))
    monkeypatch.setattr(
        automation,
        "run_guard_check",
        lambda _cfg, **kw: triggers.append(str(kw.get("trigger"))),
    )
    assert automation.run_guard_daemon(max_ticks=1, use_mutex=False) == 0
    assert triggers == ["daemon"]
