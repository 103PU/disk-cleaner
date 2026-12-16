"""Tests for Smart AI Agent Brain & Artifact Search + Multi-Signal Analyzer."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from adc.engine import agent_analyzer as aa
from adc.engine.cleaner import ExpiredPlanError, SpentPlanError, UnknownPlanError
from adc.engine.paths import install_dir
from adc.engine.settings import Settings


def _set_old_mtime(path: Path, hours_ago: float) -> None:
    ts = time.time() - hours_ago * 3600.0
    os.utime(path, (ts, ts))


def _write_sized(
    path: Path, size_bytes: int, *, hours_ago: float = 2.0, content: bytes | None = None
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if content is not None:
        path.write_bytes(content)
    else:
        path.write_bytes(b"x" * size_bytes)
    _set_old_mtime(path, hours_ago)
    return path


def _make_agy_db(
    base: Path,
    rows: list[tuple[str, str, str, str, int, int, str, int, int]],
) -> None:
    db = base / "conversation_summaries.db"
    with sqlite3.connect(db) as con:
        con.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                workspace_uris TEXT,
                status TEXT,
                not_fully_idle INTEGER,
                killed INTEGER,
                parent_conversation_id TEXT,
                nesting_depth INTEGER,
                step_count INTEGER
            )
            """
        )
        con.executemany(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


def test_recent_generated_bloat_is_safe_clean_while_preserving_md(tmp_path: Path) -> None:
    """A 2-hour-old idle brain with 99% .system_generated logs scores safe_clean,
    proving classification is content- and liveness-driven, NOT mtime-only."""
    home = tmp_path / "home"
    ws = tmp_path / "live_project"
    ws.mkdir(parents=True)
    agy = home / ".gemini" / "antigravity-cli"
    sid = "11111111-2222-3333-4444-555555555555"
    brain_dir = agy / "brain" / sid

    # 200 KB of generated step logs written 2 hours ago (well below 30d or 24h mtime cutoffs!)
    log_file = _write_sized(
        brain_dir / ".system_generated" / "logs" / "step1.log", 200_000, hours_ago=2.0
    )
    _set_old_mtime(brain_dir / ".system_generated" / "logs", 2.0)
    _set_old_mtime(brain_dir / ".system_generated", 2.0)
    # Human artifacts inside the same session
    plan_md = _write_sized(brain_dir / "plan.md", 1024, hours_ago=2.0, content=b"# My Plan\n" * 60)
    uploaded = _write_sized(brain_dir / ".user_uploaded" / "spec.txt", 512, hours_ago=2.0)
    _set_old_mtime(brain_dir, 2.0)

    _make_agy_db(
        agy,
        [(sid, "Refactor Search", ws.as_uri(), "IDLE", 0, 0, "", 0, 42)],
    )

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )

    assert len(res.items) == 1
    item = res.items[0]
    assert item.agent == "antigravity"
    assert item.kind == "generated_bloat"
    assert item.recommendation == "safe_clean"
    assert item.score >= 85
    assert item.default_delete_mode == "hard"
    assert item.workspace_exists is True
    assert "Refactor Search" in item.name
    assert item.path.lower().endswith(".system_generated")
    assert "knowledge_preserved" in item.signals

    # Plan + Execute surgical clean -> deletes .system_generated, keeps plan.md & .user_uploaded!
    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {item.node_id: item}, [item.node_id], delete_mode="auto", store=store
    )
    assert len(plan.runnable) == 1
    assert plan.has_hard_delete is True

    outcome = aa.execute_agent_clean(plan.token, store=store)
    assert outcome.deleted_items == 1
    assert outcome.reclaimed_bytes >= 200_000
    assert not log_file.exists()
    assert not (brain_dir / ".system_generated").exists()
    assert plan_md.exists()
    assert uploaded.exists()


def test_old_knowledge_brain_is_kept_not_deleted_by_age(tmp_path: Path) -> None:
    """A 60-day-old brain containing curated markdown (no .system_generated) must stay 'keep'."""
    home = tmp_path / "home"
    agy = home / ".gemini" / "antigravity-cli"
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    brain_dir = agy / "brain" / sid

    _write_sized(
        brain_dir / "architecture.md", 20_000, hours_ago=24 * 60, content=b"# Arch\n" * 2000
    )
    _write_sized(
        brain_dir / "system-state.md", 15_000, hours_ago=24 * 60, content=b"# State\n" * 1500
    )
    _set_old_mtime(brain_dir, 24 * 60)

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )

    assert len(res.items) == 1
    item = res.items[0]
    assert item.recommendation == "keep"
    assert item.score <= 25
    assert item.profile.knowledge_ratio >= 0.9


def test_active_agy_session_is_strictly_protected(tmp_path: Path) -> None:
    """Running sessions (DB running flag or recent write < 15m) get score=0, keep, and plan skip."""
    home = tmp_path / "home"
    agy = home / ".gemini" / "antigravity-cli"
    sid_running = "22222222-2222-3333-4444-555555555555"
    sid_fresh = "33333333-2222-3333-4444-555555555555"

    # Running in DB (even if mtime is 5h old)
    _write_sized(
        agy / "brain" / sid_running / ".system_generated" / "logs" / "a.log",
        50_000,
        hours_ago=5.0,
    )
    _set_old_mtime(agy / "brain" / sid_running / ".system_generated", 5.0)
    # Fresh write (2 min ago, not in DB)
    _write_sized(
        agy / "brain" / sid_fresh / ".system_generated" / "logs" / "b.log",
        50_000,
        hours_ago=0.03,
    )

    _make_agy_db(
        agy,
        [(sid_running, "Active Task", "", "CASCADE_RUN_STATUS_RUNNING", 1, 0, "", 0, 10)],
    )

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )

    by_sid = {it.session_id: it for it in res.items}
    assert by_sid[sid_running].is_active is True
    assert by_sid[sid_running].score == 0
    assert by_sid[sid_running].recommendation == "keep"
    assert "active_lock" in by_sid[sid_running].signals

    assert by_sid[sid_fresh].is_active is True
    assert by_sid[sid_fresh].score == 0
    assert by_sid[sid_fresh].recommendation == "keep"
    assert "recent_write" in by_sid[sid_fresh].signals

    # Plan refuses active items
    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {it.node_id: it for it in res.items},
        [it.node_id for it in res.items],
        store=store,
    )
    assert len(plan.runnable) == 0
    assert len(plan.items) == 2


def test_orphaned_workspace_and_subagent_signals(tmp_path: Path) -> None:
    """Missing linked workspace sets workspace_exists=False and adds orphaned_workspace signal."""
    home = tmp_path / "home"
    agy = home / ".gemini" / "antigravity-cli"
    sid = "44444444-2222-3333-4444-555555555555"
    missing_ws = tmp_path / "deleted_repo_does_not_exist"

    conv = _write_sized(agy / "conversations" / f"{sid}.pb", 100_000, hours_ago=100.0)
    _make_agy_db(
        agy,
        [(sid, "Subagent Job", missing_ws.as_uri(), "IDLE", 0, 0, "parent-1", 1, 5)],
    )

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    assert len(res.items) == 1
    item = res.items[0]
    assert item.kind == "subagent_session"
    assert item.is_subagent is True
    assert item.workspace_exists is False
    assert "orphaned_workspace" in item.signals
    assert "subagent_finished" in item.signals
    assert item.recommendation == "review"

    # Full session removal also cleans conversation_summaries.db row
    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {item.node_id: item}, [item.node_id], delete_mode="hard", store=store
    )
    out = aa.execute_agent_clean(plan.token, store=store)
    assert out.deleted_items == 1
    assert not conv.exists()
    with sqlite3.connect(agy / "conversation_summaries.db") as con:
        remaining = con.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]
    assert remaining == 0


def test_copilot_surgical_events_and_workspace_yaml(tmp_path: Path) -> None:
    """Copilot session-state surgically targets events.jsonl while keeping plan.md."""
    home = tmp_path / "home"
    ss = home / ".copilot" / "session-state" / "2fdb970b-6116-424f-a563-953358c8a77a"
    deleted_ws = tmp_path / "gone-workspace"

    _write_sized(ss / "events.jsonl", 150_000, hours_ago=4.0)
    plan_md = _write_sized(ss / "plan.md", 2_000, hours_ago=4.0, content=b"# Plan\n" * 100)
    _write_sized(
        ss / "workspace.yaml",
        100,
        hours_ago=4.0,
        content=f"cwd: {deleted_ws}\n".encode(),
    )

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )

    assert len(res.items) == 1
    item = res.items[0]
    assert item.agent == "copilot"
    assert item.kind == "generated_bloat"
    assert item.recommendation == "safe_clean"
    assert item.workspace_exists is False
    assert item.path.endswith("events.jsonl")
    assert plan_md.exists()


def test_codex_kiro_qoder_claude_ecosystem_probes_and_protections(tmp_path: Path) -> None:
    """Verifies multi-agent discovery AND protection of binaries/skills/configs."""
    home = tmp_path / "home"
    local_app = tmp_path / "local"

    # Codex: .tmp safe, session jsonl with dead cwd, .sandbox-bin MUST NOT appear
    _write_sized(home / ".codex" / ".tmp" / "scratch.tmp", 50_000, hours_ago=3.0)
    _write_sized(home / ".codex" / ".sandbox-bin" / "rg.exe", 500_000, hours_ago=500.0)
    dead_ws = tmp_path / "old-codex-ws"
    jsonl_line = json.dumps({"cwd": str(dead_ws), "role": "assistant", "tool_call": "x"}).encode()
    _write_sized(
        home / ".codex" / "sessions" / "2026" / "05" / "rollout.jsonl",
        len(jsonl_line) + 10_000,
        hours_ago=48.0,
        content=jsonl_line + b"\n" + b"{}\n" * 4000,
    )

    # Kiro: two versioned binaries in run/ -> ONLY old version flagged as stale_binary
    _write_sized(local_app / "Kiro-Cli" / "run" / "chat-cli-2.37.1.exe", 80_000, hours_ago=100.0)
    _write_sized(local_app / "Kiro-Cli" / "run" / "chat-cli-3.3.0.exe", 90_000, hours_ago=100.0)

    # Qoder: logs safe, bin/ MUST NOT appear
    _write_sized(home / ".qoder" / "logs" / "q.log", 40_000, hours_ago=5.0)
    _write_sized(home / ".qoder" / "bin" / "qoder.exe", 900_000, hours_ago=500.0)

    # Claude: cache safe, skills/ MUST NOT appear
    _write_sized(home / ".claude" / "paste-cache" / "p1.txt", 30_000, hours_ago=5.0)
    _write_sized(home / ".claude" / "skills" / "important.md", 60_000, hours_ago=500.0)

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override=str(local_app),
        roaming_appdata_override="",
        min_size_bytes=4096,
        settings=Settings(size_on_disk=False),
    )

    paths_low = [it.path.lower() for it in res.items]
    # Protected directories/binaries must NEVER appear
    assert not any(".sandbox-bin" in p for p in paths_low)
    assert not any("chat-cli-3.3.0.exe" in p for p in paths_low)
    assert not any("qoder.exe" in p for p in paths_low)
    assert not any(os.path.join(".claude", "skills").lower() in p for p in paths_low)

    # Expected findings
    assert any("chat-cli-2.37.1.exe" in p for p in paths_low)
    kiro_old = next(it for it in res.items if "chat-cli-2.37.1.exe" in it.path)
    assert kiro_old.kind == "stale_binary"
    assert kiro_old.recommendation == "review"

    codex_tmp = next(it for it in res.items if it.agent == "codex" and it.kind == "temp_cache")
    assert codex_tmp.recommendation == "safe_clean"

    codex_sess = next(
        it for it in res.items if it.agent == "codex" and it.kind == "session_transcript"
    )
    assert codex_sess.workspace_exists is False
    assert "orphaned_workspace" in codex_sess.signals


def test_heuristic_discovery_finds_unknown_brain_and_ai_jsonl(tmp_path: Path) -> None:
    """Track B discovers workspace-local .agy/tmp, unknown brain dirs, and AI jsonl dumps."""
    proj = tmp_path / "my-repo"
    # Workspace-local .agy/tmp (safe) + .agy/brain/architecture.md (NOT flagged!)
    _write_sized(proj / ".agy" / "tmp" / "dump.tmp", 50_000, hours_ago=5.0)
    _write_sized(
        proj / ".agy" / "brain" / "architecture.md",
        50_000,
        hours_ago=500.0,
        content=b"# Docs\n" * 5000,
    )

    # Unknown custom agent brain folder with UUID session subdir
    custom_brain = proj / "brain" / "99999999-2222-3333-4444-555555555555"
    _write_sized(custom_brain / "dump.log", 60_000, hours_ago=10.0)
    _set_old_mtime(proj / "brain", 10.0)

    # Giant AI JSONL file vs non-AI JSONL dataset
    ai_line = json.dumps(
        {"conversation_id": "c1", "tool_call": "bash", "role": "assistant"}
    ).encode()
    _write_sized(
        proj / "agent_dump.jsonl",
        2_200_000,
        hours_ago=10.0,
        content=ai_line + b"\n" + b" " * 2_200_000,
    )
    plain_line = json.dumps({"product_id": 1, "price": 9.99}).encode()
    _write_sized(
        proj / "catalog_data.jsonl",
        2_200_000,
        hours_ago=10.0,
        content=plain_line + b"\n" + b" " * 2_200_000,
    )

    res = aa.analyze_agent_artifacts(
        scope=str(proj),
        home_override="",
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=4096,
        settings=Settings(size_on_disk=False),
    )

    names = [it.path for it in res.items]
    assert any(p.endswith(os.path.join(".agy", "tmp")) for p in names)
    assert not any("architecture.md" in p for p in names)
    assert any(p.endswith("brain") for p in names)
    assert any(p.endswith("agent_dump.jsonl") for p in names)
    assert not any(p.endswith("catalog_data.jsonl") for p in names)


def test_token_store_lifecycle_and_live_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enforces single-use TTL tokens and live lock re-verification right before deletion."""
    store = aa.AgentPlanStore(ttl_s=600.0)
    with pytest.raises(UnknownPlanError):
        aa.execute_agent_clean("nonexistent", store=store)

    target_dir = tmp_path / "bloat"
    f = _write_sized(target_dir / "a.log", 20_000, hours_ago=5.0)
    prof = aa.profile_path(str(target_dir), force_generated=True, measure_on_disk=False)
    art = aa._evaluate_artifact(
        agent="antigravity",
        name="Bloat",
        path=str(target_dir),
        kind="generated_bloat",
        profile=prof,
        now=time.time(),
    )

    # Expired token
    expired_plan = aa.AgentCleanPlan(
        token="tok-exp",
        created_at=time.time() - 700,
        expires_at=time.time() - 10,
        items=(),
        exclusions=(),
    )
    store.put(expired_plan)
    with pytest.raises(ExpiredPlanError):
        aa.execute_agent_clean("tok-exp", store=store)

    # Live lock appears AFTER plan was created -> execute MUST skip and preserve file!
    plan = aa.plan_agent_clean({art.node_id: art}, [art.node_id], delete_mode="hard", store=store)
    monkeypatch.setattr(aa, "_is_artifact_live_now", lambda _item: True)
    outcome = aa.execute_agent_clean(plan.token, store=store)
    assert outcome.deleted_items == 0
    assert outcome.skipped_items == 1
    assert f.exists()

    # Re-spending the same token raises SpentPlanError
    with pytest.raises(SpentPlanError):
        aa.execute_agent_clean(plan.token, store=store)


def test_guard_blocks_install_dir_and_user_exclusions(tmp_path: Path) -> None:
    """Artifacts inside install_dir() or user exclusions are marked protected and un-cleanable."""
    # User exclusion check
    target_dir = tmp_path / "excluded_bloat"
    _write_sized(target_dir / "a.log", 20_000, hours_ago=5.0)
    prof = aa.profile_path(str(target_dir), force_generated=True, measure_on_disk=False)
    art = aa._evaluate_artifact(
        agent="codex",
        name="Excluded",
        path=str(target_dir),
        kind="temp_cache",
        profile=prof,
        now=time.time(),
        exclusions=(str(target_dir),),
    )
    assert art.is_protected is True
    assert art.score == 0
    assert art.recommendation == "keep"
    assert "guard_protected" in art.signals

    # Guard also hard-blocks install_dir()
    assert aa._guard_allows(str(install_dir() / ".agy" / "tmp")) is False


def test_junction_preexisting_and_toctou_swap_are_blocked(tmp_path: Path) -> None:
    """NTFS junctions at scan time OR swapped between plan and execute must NEVER be deleted."""
    if sys.platform != "win32":
        pytest.skip("NTFS junction test is Windows-only")

    victim = tmp_path / "victim_precious_code"
    victim.mkdir()
    precious = victim / "do_not_delete.txt"
    precious.write_text("CRITICAL USER DATA", encoding="utf-8")

    # 1. Pre-existing junction at .system_generated -> profile_path returns empty & probe skips it
    home1 = tmp_path / "home1"
    sid1 = "11111111-1111-1111-1111-111111111111"
    brain1 = home1 / ".gemini" / "antigravity-cli" / "brain" / sid1
    brain1.mkdir(parents=True)
    junc1 = brain1 / ".system_generated"
    cmd_exe = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
    subprocess.run(
        [cmd_exe, "/c", "mklink", "/J", str(junc1), str(victim)],
        check=True,
        capture_output=True,
    )
    try:
        assert aa.profile_path(str(junc1), measure_on_disk=False).total_bytes == 0
        res1 = aa.analyze_agent_artifacts(
            scope="agents",
            home_override=str(home1),
            local_appdata_override="",
            roaming_appdata_override="",
            min_size_bytes=1,
            settings=Settings(size_on_disk=False),
        )
        assert not any(".system_generated" in it.path for it in res1.items)
        assert precious.exists()
    finally:
        if junc1.exists() or os.path.lexists(junc1):
            os.rmdir(junc1)

    # 2. TOCTOU attack: real .system_generated planned -> swapped to NTFS junction -> execute
    home2 = tmp_path / "home2"
    sg2 = (
        home2
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / "22222222-1111-1111-1111-111111111111"
        / ".system_generated"
    )
    _write_sized(sg2 / "step.log", 40_000, hours_ago=4.0)
    _set_old_mtime(sg2, 4.0)

    res2 = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home2),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    assert len(res2.items) == 1
    item = res2.items[0]

    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {item.node_id: item}, [item.node_id], delete_mode="hard", store=store
    )
    assert len(plan.runnable) == 1

    # Swap target dir with NTFS junction -> victim!
    shutil.rmtree(sg2)
    subprocess.run(
        [cmd_exe, "/c", "mklink", "/J", str(sg2), str(victim)],
        check=True,
        capture_output=True,
    )
    try:
        outcome = aa.execute_agent_clean(plan.token, store=store)
        assert outcome.deleted_items == 0
        assert outcome.skipped_items == 1
        assert len(outcome.errors) == 1
        assert precious.exists()
        assert precious.read_text(encoding="utf-8") == "CRITICAL USER DATA"
    finally:
        if sg2.exists() or os.path.lexists(sg2):
            os.rmdir(sg2)


def test_overlap_dedup_and_sqlite_sidecar_handling(tmp_path: Path) -> None:
    """Overlapping Track A + Track B roots never double-count, and -wal/-shm are not standalone."""
    home = tmp_path / "home"
    agy = home / ".gemini" / "antigravity-cli"
    sid = "55555555-2222-3333-4444-555555555555"
    sg = agy / "brain" / sid / ".system_generated"
    _write_sized(sg / "step.log", 50_000, hours_ago=4.0)
    _set_old_mtime(sg, 4.0)

    # Also add conversations/<sid>.db + -wal + -shm
    conv_db = _write_sized(agy / "conversations" / f"{sid}.db", 60_000, hours_ago=48.0)
    conv_wal = _write_sized(agy / "conversations" / f"{sid}.db-wal", 30_000, hours_ago=48.0)
    conv_shm = _write_sized(agy / "conversations" / f"{sid}.db-shm", 32_768, hours_ago=48.0)

    res = aa.analyze_agent_artifacts(
        scope="agents",
        extra_roots=[str(home / ".gemini")],
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )

    paths = [it.path for it in res.items]
    # Must contain surgical .system_generated and primary .db, NEVER parent brain/ or -wal/-shm
    assert any(p.endswith(".system_generated") for p in paths)
    assert any(p.endswith(f"{sid}.db") for p in paths)
    assert not any(p.endswith("brain") for p in paths)
    assert not any(p.endswith("-wal") or p.endswith("-shm") for p in paths)
    assert len(res.items) == 2

    # Deleting primary .db also cleans unlocked -wal/-shm sidecars
    db_item = next(it for it in res.items if it.path.endswith(f"{sid}.db"))
    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {db_item.node_id: db_item}, [db_item.node_id], delete_mode="hard", store=store
    )
    out = aa.execute_agent_clean(plan.token, store=store)
    assert out.deleted_items == 1
    assert not conv_db.exists()
    assert not conv_wal.exists()
    assert not conv_shm.exists()


def test_live_recheck_copilot_lock_agy_db_recent_write_and_readonly_file(tmp_path: Path) -> None:
    """TOCTOU liveness catches Copilot parent locks, AGY DB running state, and fresh writes."""
    home = tmp_path / "home"
    ss = home / ".copilot" / "session-state" / "2fdb970b-6116-424f-a563-953358c8a77a"
    ev = _write_sized(ss / "events.jsonl", 50_000, hours_ago=4.0)

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    assert len(res.items) == 1
    item = res.items[0]
    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {item.node_id: item}, [item.node_id], delete_mode="hard", store=store
    )

    # 1. Copilot wakes up and holds an open lock inside parent session-state/<uuid>/inuse.lock
    lk = ss / "inuse.lock"
    with open(lk, "wb") as fh:
        fh.write(b"live")
        fh.flush()
        assert aa._is_artifact_live_now(plan.items[0]) is True
        outcome = aa.execute_agent_clean(plan.token, store=store)
        assert outcome.deleted_items == 0
        assert outcome.skipped_items == 1
        assert ev.exists()

    # 2. Fresh write after planning also makes _is_artifact_live_now True
    plan2 = aa.plan_agent_clean(
        {item.node_id: item}, [item.node_id], delete_mode="hard", store=store
    )
    now_ts = time.time()
    os.utime(ev, (now_ts, now_ts))
    assert aa._is_artifact_live_now(plan2.items[0]) is True

    # 3. AGY DB flips to RUNNING after planning -> _is_artifact_live_now returns True
    agy = home / ".gemini" / "antigravity-cli"
    sid = "66666666-2222-3333-4444-555555555555"
    sg = agy / "brain" / sid / ".system_generated"
    _write_sized(sg / "step.log", 20_000, hours_ago=4.0)
    _set_old_mtime(sg, 4.0)
    _make_agy_db(agy, [(sid, "Task", "", "IDLE", 0, 0, "", 0, 1)])

    res_agy = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    agy_item = next(it for it in res_agy.items if it.session_id == sid)
    plan_agy = aa.plan_agent_clean(
        {agy_item.node_id: agy_item}, [agy_item.node_id], delete_mode="hard", store=store
    )
    assert aa._is_artifact_live_now(plan_agy.items[0]) is False
    with sqlite3.connect(agy / "conversation_summaries.db") as con:
        con.execute(
            "UPDATE conversation_summaries SET status = 'CASCADE_RUN_STATUS_RUNNING', "
            "not_fully_idle = 1 WHERE conversation_id = ?",
            (sid,),
        )
    assert aa._is_artifact_live_now(plan_agy.items[0]) is True

    # 4. Read-only single file hard delete succeeds via _hard_remove_file
    ro_file = _write_sized(tmp_path / "readonly.log", 4096, hours_ago=4.0)
    os.chmod(ro_file, stat.S_IREAD)
    assert aa._hard_remove_file(str(ro_file)) is None
    assert not ro_file.exists()


def test_workspace_agy_and_antigravity_brain_system_generated_surgical_split(
    tmp_path: Path,
) -> None:
    """Track B splits .agy/.antigravity brain/.system_generated and
    brain/<session>/.system_generated as generated_bloat while preserving .md docs."""
    repo1 = tmp_path / "repo-one"
    repo2 = tmp_path / "repo-two"

    # 1. .agy/brain/.system_generated (direct) + curated architecture.md beside it
    direct_sg_log = _write_sized(
        repo1 / ".agy" / "brain" / ".system_generated" / "steps" / "s1.log",
        60_000,
        hours_ago=3.0,
    )
    _set_old_mtime(repo1 / ".agy" / "brain" / ".system_generated" / "steps", 3.0)
    _set_old_mtime(repo1 / ".agy" / "brain" / ".system_generated", 3.0)
    arch_md = _write_sized(
        repo1 / ".agy" / "brain" / "architecture.md",
        10_000,
        hours_ago=200.0,
        content=b"# Curated Architecture\n" * 400,
    )

    # 2. .agy/brain/<session>/.system_generated + sibling plan.md
    sid = "11111111-2222-3333-4444-555555555555"
    sess_sg_log = _write_sized(
        repo1 / ".agy" / "brain" / sid / ".system_generated" / "logs" / "step.log",
        80_000,
        hours_ago=3.0,
    )
    _set_old_mtime(repo1 / ".agy" / "brain" / sid / ".system_generated" / "logs", 3.0)
    _set_old_mtime(repo1 / ".agy" / "brain" / sid / ".system_generated", 3.0)
    plan_md = _write_sized(
        repo1 / ".agy" / "brain" / sid / "plan.md",
        4_000,
        hours_ago=200.0,
        content=b"# Session Plan\n" * 200,
    )

    # 3. Fresh active session inside .agy/brain/active-sess/.system_generated -> MUST stay keep!
    active_sg_log = _write_sized(
        repo1 / ".agy" / "brain" / "active-sess" / ".system_generated" / "logs" / "live.log",
        70_000,
        hours_ago=0.02,
    )

    # 4. Transient .agy/tmp still surfaced as temp_cache
    tmp_dump = _write_sized(repo1 / ".agy" / "tmp" / "scratch.tmp", 40_000, hours_ago=3.0)
    _set_old_mtime(repo1 / ".agy" / "tmp", 3.0)

    # 5. .antigravity/brain/<session>/.system_generated + sibling notes.md
    antig_sg_log = _write_sized(
        repo2 / ".antigravity" / "brain" / "sess-x" / ".system_generated" / "logs" / "run.log",
        50_000,
        hours_ago=4.0,
    )
    _set_old_mtime(repo2 / ".antigravity" / "brain" / "sess-x" / ".system_generated" / "logs", 4.0)
    _set_old_mtime(repo2 / ".antigravity" / "brain" / "sess-x" / ".system_generated", 4.0)
    notes_md = _write_sized(
        repo2 / ".antigravity" / "brain" / "sess-x" / "notes.md",
        4_000,
        hours_ago=200.0,
        content=b"# Keep Notes\n" * 200,
    )

    res = aa.analyze_agent_artifacts(
        scope=str(tmp_path),
        home_override="",
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=4096,
        settings=Settings(size_on_disk=False),
    )

    by_norm = {os.path.normcase(os.path.abspath(it.path)): it for it in res.items}
    exp_direct_sg = os.path.normcase(
        os.path.abspath(repo1 / ".agy" / "brain" / ".system_generated")
    )
    exp_sess_sg = os.path.normcase(
        os.path.abspath(repo1 / ".agy" / "brain" / sid / ".system_generated")
    )
    exp_active_sg = os.path.normcase(
        os.path.abspath(repo1 / ".agy" / "brain" / "active-sess" / ".system_generated")
    )
    exp_tmp = os.path.normcase(os.path.abspath(repo1 / ".agy" / "tmp"))
    exp_antig_sg = os.path.normcase(
        os.path.abspath(repo2 / ".antigravity" / "brain" / "sess-x" / ".system_generated")
    )

    assert exp_direct_sg in by_norm
    assert exp_sess_sg in by_norm
    assert exp_active_sg in by_norm
    assert exp_tmp in by_norm
    assert exp_antig_sg in by_norm

    for key in (exp_direct_sg, exp_sess_sg, exp_antig_sg):
        it = by_norm[key]
        assert it.kind == "generated_bloat"
        assert it.recommendation == "safe_clean"
        assert it.is_active is False
        assert "knowledge_preserved" in it.signals

    assert by_norm[exp_active_sg].kind == "generated_bloat"
    assert by_norm[exp_active_sg].is_active is True
    assert by_norm[exp_active_sg].recommendation == "keep"
    assert by_norm[exp_active_sg].score == 0

    assert by_norm[exp_tmp].kind == "temp_cache"
    assert by_norm[exp_tmp].recommendation == "safe_clean"

    # Never flag .agy/brain itself or any markdown docs
    assert not any(
        p.endswith(".md") or p.endswith(os.path.join(".agy", "brain")) for p in by_norm
    )

    # Plan & execute all safe_clean items -> bloat removed, .md & active session preserved!
    safe_items = [it for it in res.items if it.recommendation == "safe_clean"]
    assert len(safe_items) == 4
    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {it.node_id: it for it in safe_items},
        [it.node_id for it in safe_items],
        delete_mode="auto",
        store=store,
    )
    assert len(plan.runnable) == 4
    out = aa.execute_agent_clean(plan.token, store=store)
    assert out.deleted_items == 4
    assert not direct_sg_log.exists()
    assert not sess_sg_log.exists()
    assert not tmp_dump.exists()
    assert not antig_sg_log.exists()
    assert arch_md.exists()
    assert plan_md.exists()
    assert notes_md.exists()
    assert active_sg_log.exists()


def test_workspace_agy_brain_junction_is_never_scanned_or_deleted(tmp_path: Path) -> None:
    """An NTFS junction at .agy/brain/.system_generated must be ignored completely."""
    if sys.platform != "win32":
        pytest.skip("NTFS junction test is Windows-only")

    victim = tmp_path / "victim_docs"
    victim.mkdir()
    precious = victim / "keep.log"
    precious.write_bytes(b"v" * 20_000)

    repo = tmp_path / "repo-junc"
    brain = repo / ".agy" / "brain"
    brain.mkdir(parents=True)
    junc = brain / ".system_generated"
    cmd_exe = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
    subprocess.run(
        [cmd_exe, "/c", "mklink", "/J", str(junc), str(victim)],
        check=True,
        capture_output=True,
    )
    try:
        res = aa.analyze_agent_artifacts(
            scope=str(repo),
            home_override="",
            local_appdata_override="",
            roaming_appdata_override="",
            min_size_bytes=1,
            settings=Settings(size_on_disk=False),
        )
        assert not any(".system_generated" in it.path for it in res.items)
        assert precious.exists()
    finally:
        if junc.exists() or os.path.lexists(junc):
            os.rmdir(junc)


def test_workspace_agy_edge_cases_logs_nested_active_sibling_direct_scope_and_brain_split(
    tmp_path: Path,
) -> None:
    """Covers Track B edge cases:
    1. .agy containing ONLY logs/ (no brain/tmp/scratch) is surfaced as temp_cache.
    2. Nested .agy/brain/<group>/<session>/.system_generated (depth > 1) is split surgically.
    3. Fresh sibling plan.md in .agy/brain/<session>/ marks .system_generated active & keep,
       and TOCTOU _is_artifact_live_now catches post-plan writes to sibling plan.md.
    4. Direct scope=repo/.agy probes .agy children instead of returning empty.
    5. Non-.agy repo/brain/<uuid>/.system_generated splits surgically while keeping plan.md.
    6. volume_filter normalizes colon/slash suffixes ('e:').
    """
    # 1. .agy/logs-only
    logs_repo = tmp_path / "repo-logs"
    log_f = _write_sized(logs_repo / ".agy" / "logs" / "agent.log", 20_000, hours_ago=4.0)
    _set_old_mtime(log_f.parent, 4.0)

    # 2. Nested .agy/brain/team/sess/.system_generated + sibling guide.md
    deep_repo = tmp_path / "repo-deep"
    deep_sg = deep_repo / ".agy" / "brain" / "team" / "sess" / ".system_generated"
    _write_sized(deep_sg / "steps" / "s1.log", 30_000, hours_ago=4.0)
    _set_old_mtime(deep_sg / "steps", 4.0)
    _set_old_mtime(deep_sg, 4.0)
    guide_md = _write_sized(
        deep_repo / ".agy" / "brain" / "team" / "sess" / "guide.md",
        4_000,
        hours_ago=200.0,
        content=b"# Guide\n" * 200,
    )

    # 3. Active sibling plan.md written right now alongside old .system_generated
    live_repo = tmp_path / "repo-live"
    live_sg = live_repo / ".agy" / "brain" / "sess-live" / ".system_generated"
    _write_sized(live_sg / "logs" / "old.log", 30_000, hours_ago=4.0)
    _set_old_mtime(live_sg / "logs", 4.0)
    _set_old_mtime(live_sg, 4.0)
    (live_repo / ".agy" / "brain" / "sess-live" / "plan.md").write_text(
        "# actively being edited right now", encoding="utf-8"
    )

    # 4. Non-.agy repo/brain/<uuid>/.system_generated + sibling plan.md
    plain_repo = tmp_path / "repo-plain"
    sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    plain_sg = plain_repo / "brain" / sid / ".system_generated"
    _write_sized(plain_sg / "logs" / "step.log", 40_000, hours_ago=4.0)
    _set_old_mtime(plain_sg / "logs", 4.0)
    _set_old_mtime(plain_sg, 4.0)
    plain_md = _write_sized(
        plain_repo / "brain" / sid / "plan.md",
        4_000,
        hours_ago=200.0,
        content=b"# Keep plain plan\n" * 150,
    )

    vol_ltr = str(tmp_path.drive).rstrip(":").upper()
    vfilter = (f"{vol_ltr.lower()}:",) if vol_ltr else None

    res = aa.analyze_agent_artifacts(
        scope=str(tmp_path),
        home_override="",
        local_appdata_override="",
        roaming_appdata_override="",
        volume_filter=vfilter,
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    by_norm = {os.path.normcase(os.path.abspath(it.path)): it for it in res.items}

    k_logs = os.path.normcase(os.path.abspath(logs_repo / ".agy" / "logs"))
    k_deep = os.path.normcase(os.path.abspath(deep_sg))
    k_live = os.path.normcase(os.path.abspath(live_sg))
    k_plain = os.path.normcase(os.path.abspath(plain_sg))

    assert k_logs in by_norm
    assert by_norm[k_logs].kind == "temp_cache"
    assert by_norm[k_logs].recommendation == "safe_clean"

    assert k_deep in by_norm
    assert by_norm[k_deep].kind == "generated_bloat"
    assert by_norm[k_deep].recommendation == "safe_clean"
    assert "knowledge_preserved" in by_norm[k_deep].signals

    assert k_live in by_norm
    assert by_norm[k_live].is_active is True
    assert by_norm[k_live].recommendation == "keep"

    assert k_plain in by_norm
    assert by_norm[k_plain].kind == "generated_bloat"
    assert by_norm[k_plain].recommendation == "safe_clean"
    assert os.path.normcase(os.path.abspath(plain_repo / "brain")) not in by_norm

    # Direct scope pointing at .agy itself also finds .agy/logs
    direct_res = aa.analyze_agent_artifacts(
        scope=str(logs_repo / ".agy"),
        home_override="",
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    assert any(
        os.path.normcase(os.path.abspath(it.path)) == k_logs for it in direct_res.items
    )

    # TOCTOU: post-plan fresh edit to sibling guide.md prevents deleting deep_sg
    deep_item = by_norm[k_deep]
    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {deep_item.node_id: deep_item}, [deep_item.node_id], delete_mode="hard", store=store
    )
    assert len(plan.runnable) == 1
    now_ts = time.time()
    os.utime(guide_md, (now_ts, now_ts))
    assert aa._is_artifact_live_now(plan.items[0]) is True
    out = aa.execute_agent_clean(plan.token, store=store)
    assert out.deleted_items == 0
    assert out.skipped_items == 1
    assert guide_md.exists()
    assert plain_md.exists()


def test_sqlite_uri_encoding_with_spaces_hash_percent_and_vietnamese_unicode(
    tmp_path: Path,
) -> None:
    """SQLite read-only URI must succeed when %USERPROFILE% has spaces, '#', '%', and Unicode."""
    home = tmp_path / "Nguyễn Văn Ánh #1 (100% Work)"
    ws = tmp_path / "Dự án #2 (50% xong)"
    ws.mkdir(parents=True)
    agy = home / ".gemini" / "antigravity-cli"
    sid_idle = "77777777-2222-3333-4444-555555555555"
    sid_run = "88888888-2222-3333-4444-555555555555"

    idle_log = _write_sized(
        agy / "brain" / sid_idle / ".system_generated" / "logs" / "step.log",
        60_000,
        hours_ago=3.0,
    )
    _set_old_mtime(idle_log.parent, 3.0)
    _set_old_mtime(idle_log.parent.parent, 3.0)
    plan_md = _write_sized(
        agy / "brain" / sid_idle / "plan.md",
        2_000,
        hours_ago=3.0,
        content=b"# Vietnamese Plan\n" * 60,
    )

    run_log = _write_sized(
        agy / "brain" / sid_run / ".system_generated" / "logs" / "live.log",
        60_000,
        hours_ago=4.0,
    )
    _set_old_mtime(run_log.parent, 4.0)
    _set_old_mtime(run_log.parent.parent, 4.0)

    _make_agy_db(
        agy,
        [
            (sid_idle, "Dọn dẹp #1 100%", ws.as_uri(), "IDLE", 0, 0, "", 0, 12),
            (sid_run, "Phiên đang chạy", ws.as_uri(), "CASCADE_RUN_STATUS_RUNNING", 1, 0, "", 0, 9),
        ],
    )

    db_file = agy / "conversation_summaries.db"
    encoded_uri = aa._sqlite_ro_uri(str(db_file))
    assert encoded_uri.endswith("?mode=ro")
    assert "%23" in encoded_uri
    assert "%25" in encoded_uri
    assert "%20" in encoded_uri

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    by_sid = {it.session_id: it for it in res.items}
    assert sid_idle in by_sid
    assert sid_run in by_sid

    assert "Dọn dẹp #1 100%" in by_sid[sid_idle].name
    assert by_sid[sid_idle].workspace_exists is True
    assert by_sid[sid_idle].is_active is False
    assert by_sid[sid_idle].recommendation == "safe_clean"

    assert by_sid[sid_run].is_active is True
    assert by_sid[sid_run].recommendation == "keep"
    assert by_sid[sid_run].score == 0

    assert aa._agy_session_running_in_db(str(agy), sid_run) is True
    assert aa._agy_session_running_in_db(str(agy), sid_idle) is False

    # Surgical delete succeeds under Unicode/#/space/% path and preserves plan.md
    store = aa.AgentPlanStore()
    plan = aa.plan_agent_clean(
        {by_sid[sid_idle].node_id: by_sid[sid_idle]},
        [by_sid[sid_idle].node_id],
        delete_mode="hard",
        store=store,
    )
    out = aa.execute_agent_clean(plan.token, store=store)
    assert out.deleted_items == 1
    assert not idle_log.exists()
    assert plan_md.exists()


def test_corrupted_sqlite_db_sqlite_busy_and_malformed_jsonl_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corrupted .db, SQLITE_BUSY locks, and malformed .jsonl must degrade cleanly."""
    home = tmp_path / "home"
    agy = home / ".gemini" / "antigravity-cli"
    sid = "99999999-2222-3333-4444-555555555555"
    _write_sized(
        agy / "brain" / sid / ".system_generated" / "logs" / "step.log",
        50_000,
        hours_ago=4.0,
    )
    _set_old_mtime(agy / "brain" / sid / ".system_generated", 4.0)

    # 1. Corrupted non-SQLite bytes in conversation_summaries.db
    db_file = agy / "conversation_summaries.db"
    db_file.write_bytes(b"\x00\xffNOT_A_VALID_SQLITE_DATABASE_HEADER" * 20)
    meta, locks = aa._load_agy_metadata(str(agy))
    assert meta == {}
    assert locks == set()
    assert aa._agy_session_running_in_db(str(agy), sid) is False

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    assert len(res.items) == 1
    assert res.items[0].recommendation == "safe_clean"

    # 2. Valid SQLite DB missing the expected table
    db_file.unlink()
    con_empty = sqlite3.connect(db_file)
    try:
        con_empty.execute("CREATE TABLE unrelated (id INTEGER)")
        con_empty.commit()
    finally:
        con_empty.close()
    assert aa._load_agy_metadata(str(agy)) == ({}, set())
    assert aa._agy_session_running_in_db(str(agy), sid) is False

    # 3. SQLITE_BUSY / locked DB -> _agy_session_running_in_db fails SAFE (returns True)
    def raise_busy(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(aa, "_open_sqlite_ro", raise_busy)
    assert aa._agy_session_running_in_db(str(agy), sid) is True
    assert aa._load_agy_metadata(str(agy)) == ({}, set())
    monkeypatch.undo()

    # 4. Malformed JSONL & BOM-prefixed JSONL resilience
    bom_ws = tmp_path / "bom_workspace"
    bom_ws.mkdir()
    bom_jsonl = tmp_path / "bom.jsonl"
    bom_jsonl.write_bytes(
        b"\xef\xbb\xbf"
        + json.dumps({"cwd": str(bom_ws), "tool_call": "x", "assistant": True}).encode("utf-8")
        + b"\n"
    )
    assert aa._extract_cwd_from_jsonl(str(bom_jsonl)) == os.path.normpath(str(bom_ws))
    assert aa._looks_like_ai_jsonl(str(bom_jsonl)) is True

    bad_jsonl = tmp_path / "corrupt.jsonl"
    bad_jsonl.write_bytes(b"\xff\xfe\x00\x01{broken json\n[1,2,3]\n" + b"{" * 2000 + b"\n")
    assert aa._extract_cwd_from_jsonl(str(bad_jsonl)) is None
    assert aa._looks_like_ai_jsonl(str(bad_jsonl)) is False


def test_posix_lock_volume_filter_and_xdg_macos_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulated POSIX hosts: safe lock probes, empty volume_letter, and XDG/macOS roots."""
    import errno as errno_mod
    import types

    monkeypatch.setattr(aa.win, "IS_WINDOWS", False)
    monkeypatch.setattr(aa, "volume_letter", lambda _p: "")

    # 1. Read-only file on POSIX must NEVER be falsely reported as locked
    ro_file = _write_sized(tmp_path / "readonly.log", 2048, hours_ago=5.0)
    os.chmod(ro_file, stat.S_IREAD)
    try:
        assert aa._is_lock_held(str(ro_file)) is False
    finally:
        os.chmod(ro_file, stat.S_IWRITE)

    # 2. POSIX PID lock files: dead PID -> False, live PID -> True, EPERM -> True
    dead_lock = tmp_path / "dead.lock"
    dead_lock.write_text("999999", encoding="utf-8")
    monkeypatch.setattr(os, "kill", lambda _pid, _sig: (_ for _ in ()).throw(ProcessLookupError()))
    assert aa._is_lock_held(str(dead_lock)) is False

    live_lock = tmp_path / "live.lock"
    live_lock.write_text(json.dumps({"pid": 4242}), encoding="utf-8")
    monkeypatch.setattr(os, "kill", lambda _pid, _sig: None)
    assert aa._is_lock_held(str(live_lock)) is True

    monkeypatch.setattr(os, "kill", lambda _pid, _sig: (_ for _ in ()).throw(PermissionError()))
    assert aa._is_lock_held(str(live_lock)) is True

    # 3. POSIX fcntl advisory flock: BlockingIOError -> True; EROFS -> False
    fake_fcntl_busy = types.SimpleNamespace(
        LOCK_EX=2,
        LOCK_NB=4,
        LOCK_UN=8,
        flock=lambda _fd, _op: (_ for _ in ()).throw(BlockingIOError()),
    )
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl_busy)
    data_f = _write_sized(tmp_path / "busy.jsonl", 2048, hours_ago=5.0)
    assert aa._is_lock_held(str(data_f)) is True

    fake_fcntl_rofs = types.SimpleNamespace(
        LOCK_EX=2,
        LOCK_NB=4,
        LOCK_UN=8,
        flock=lambda _fd, _op: (_ for _ in ()).throw(OSError(errno_mod.EROFS, "Read-only FS")),
    )
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl_rofs)
    assert aa._is_lock_held(str(data_f)) is False
    monkeypatch.delitem(sys.modules, "fcntl", raising=False)

    # 4. Linux XDG discovery (~/.config, ~/.local/share, ~/.cache) with empty volume_letter
    monkeypatch.setattr(sys, "platform", "linux")
    linux_home = tmp_path / "linux_home"
    _write_sized(linux_home / ".codex" / ".tmp" / "t.tmp", 16_000, hours_ago=5.0)
    _write_sized(linux_home / ".config" / "Cursor" / "logs" / "c.log", 16_000, hours_ago=5.0)
    _write_sized(
        linux_home / ".local" / "share" / "Kiro-Cli" / "kas" / "k.bin",
        16_000,
        hours_ago=5.0,
    )
    _write_sized(linux_home / ".cache" / "copilot" / "pkg" / "p.bin", 16_000, hours_ago=5.0)
    for sub in (
        linux_home / ".codex" / ".tmp",
        linux_home / ".config" / "Cursor" / "logs",
        linux_home / ".local" / "share" / "Kiro-Cli" / "kas",
        linux_home / ".cache" / "copilot" / "pkg",
    ):
        _set_old_mtime(sub, 5.0)

    res_linux = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(linux_home),
        local_appdata_override=None,
        roaming_appdata_override=None,
        volume_filter=None,
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    agents_found = {it.agent for it in res_linux.items}
    assert {"codex", "cursor", "kiro", "copilot"}.issubset(agents_found)
    assert all(it.volume == "" for it in res_linux.items)

    # POSIX "/" volume_filter keeps POSIX items; unrelated Windows "C" filter excludes them
    res_slash = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(linux_home),
        local_appdata_override=None,
        roaming_appdata_override=None,
        volume_filter=("/",),
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    assert len(res_slash.items) == len(res_linux.items)

    res_c_only = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(linux_home),
        local_appdata_override=None,
        roaming_appdata_override=None,
        volume_filter=("C",),
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    assert res_c_only.items == []

    # 5. macOS discovery (~/Library/Application Support & ~/Library/Caches)
    monkeypatch.setattr(sys, "platform", "darwin")
    mac_home = tmp_path / "mac_home"
    _write_sized(
        mac_home / "Library" / "Application Support" / "Cursor" / "logs" / "m.log",
        16_000,
        hours_ago=5.0,
    )
    _write_sized(
        mac_home / "Library" / "Caches" / "copilot" / "pkg" / "m.bin",
        16_000,
        hours_ago=5.0,
    )
    _set_old_mtime(mac_home / "Library" / "Application Support" / "Cursor" / "logs", 5.0)
    _set_old_mtime(mac_home / "Library" / "Caches" / "copilot" / "pkg", 5.0)

    res_mac = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(mac_home),
        local_appdata_override=None,
        roaming_appdata_override=None,
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    mac_agents = {it.agent for it in res_mac.items}
    assert {"cursor", "copilot"}.issubset(mac_agents)


def test_windows_onedrive_redirected_profile_and_claude_jsonl_cwd(tmp_path: Path) -> None:
    """OneDrive paths with spaces/hyphens must not be misclassified as orphaned workspaces."""
    home = tmp_path / "home"
    onedrive = tmp_path / "OneDrive - Contoso Corp"
    live_proj = onedrive / "My Space App"
    live_proj.mkdir(parents=True)

    # Claude encoded folder name mangles spaces into hyphens, so .jsonl cwd must take priority!
    claude_proj = (
        home / ".claude" / "projects" / "C--Users-Alice-OneDrive---Contoso-Corp-My-Space-App"
    )
    line = json.dumps({"cwd": str(live_proj), "role": "assistant", "tool_call": "read"}).encode()
    _write_sized(
        claude_proj / "session.jsonl",
        len(line) + 10_000,
        hours_ago=48.0,
        content=line + b"\n" + b"{}\n" * 3500,
    )
    _set_old_mtime(claude_proj, 48.0)

    # OneDrive-redirected Antigravity-Archive
    arch = onedrive / "Antigravity-Archive" / "snap-2025"
    _write_sized(arch / "dump.log", 20_000, hours_ago=200.0)
    _set_old_mtime(arch, 200.0)

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override="",
        roaming_appdata_override="",
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    claude_items = [it for it in res.items if it.agent == "claude"]
    assert len(claude_items) == 1
    assert claude_items[0].workspace_exists is True
    assert "orphaned_workspace" not in claude_items[0].signals

    # Direct _probe_antigravity with OneDrive archive root discovers redirected archive
    agy_items = aa._probe_antigravity(
        str(home),
        now=time.time(),
        min_size_bytes=1024,
        measure_on_disk=False,
        exclusions=(),
        cancel=None,
        deadline=None,
        extra_archive_roots=[str(onedrive / "Antigravity-Archive")],
    )
    assert any(it.kind == "stale_archive" and "snap-2025" in it.name for it in agy_items)

    # POSIX Claude dir name decoding & raw space-containing / UNC workspace URI decoding
    assert aa._decode_claude_project_dir_name("-home-alice-demo") == "/home/alice/demo"
    assert aa._decode_workspace_uri(str(live_proj)) == os.path.normpath(str(live_proj))
    assert aa._decode_workspace_uri("file://fileserver/team/repo") == os.path.normpath(
        r"\\fileserver\team\repo"
    )


def test_superseded_versions_old_backups_and_auto_ai_hard_delete(tmp_path: Path) -> None:
    """Track A discovers old Claude/Devin versions, .exe.old backups, Grok/Headroom/9Router bloat,
    and auto_ai plans use hard deletion so physical free space increases immediately."""
    home = tmp_path / "home"
    local_app = tmp_path / "local"
    roam_app = tmp_path / "roam"

    # Claude Code superseded versions: 2.1.316 (old) vs 2.1.334 (newest kept)
    claude_vers = home / ".local" / "share" / "claude" / "versions"
    _write_sized(claude_vers / "2.1.316", 20_000, hours_ago=72.0)
    _write_sized(claude_vers / "2.1.334", 25_000, hours_ago=72.0)

    # Devin CLI superseded _versions dirs: 3000.12.57 (old) vs 3000.17.20 (newest kept)
    dev_old = local_app / "devin" / "cli" / "_versions" / "3000.12.57"
    dev_new = local_app / "devin" / "cli" / "_versions" / "3000.17.20"
    _write_sized(dev_old / "devin.exe", 20_000, hours_ago=72.0)
    _write_sized(dev_new / "devin.exe", 25_000, hours_ago=72.0)

    # AGY & Grok .exe*.old updater leftovers + Grok downloads + Headroom logs + 9Router .bak
    agy_live = local_app / "agy" / "bin" / "agy.exe"
    agy_old = local_app / "agy" / "bin" / "agy.exe.1797413290.old"
    _write_sized(agy_live, 30_000, hours_ago=72.0)
    _write_sized(agy_old, 20_000, hours_ago=72.0)
    _write_sized(home / ".grok" / "bin" / "grok.exe", 30_000, hours_ago=72.0)
    _write_sized(home / ".grok" / "bin" / "grok.exe.old", 20_000, hours_ago=72.0)
    _write_sized(home / ".grok" / "downloads" / "grok-1.0.97", 20_000, hours_ago=72.0)
    _write_sized(home / ".headroom" / "logs" / "proxy.log", 20_000, hours_ago=72.0)
    r9_live = roam_app / "9router" / "db" / "data.sqlite"
    r9_bak = roam_app / "9router" / "db" / "data.sqlite.bak-20260707"
    _write_sized(r9_live, 50_000, hours_ago=72.0)
    _write_sized(r9_bak, 20_000, hours_ago=72.0)

    res = aa.analyze_agent_artifacts(
        scope="agents",
        home_override=str(home),
        local_appdata_override=str(local_app),
        roaming_appdata_override=str(roam_app),
        min_size_bytes=1024,
        settings=Settings(size_on_disk=False),
    )
    paths_found = {os.path.normcase(it.path) for it in res.items}
    assert os.path.normcase(str(claude_vers / "2.1.316")) in paths_found
    assert os.path.normcase(str(claude_vers / "2.1.334")) not in paths_found
    assert os.path.normcase(str(dev_old)) in paths_found
    assert os.path.normcase(str(dev_new)) not in paths_found
    assert os.path.normcase(str(agy_old)) in paths_found
    assert os.path.normcase(str(agy_live)) not in paths_found
    assert os.path.normcase(str(home / ".grok" / "bin" / "grok.exe.old")) in paths_found
    assert os.path.normcase(str(home / ".grok" / "bin" / "grok.exe")) not in paths_found
    assert os.path.normcase(str(home / ".grok" / "downloads")) in paths_found
    assert os.path.normcase(str(home / ".headroom" / "logs")) in paths_found
    assert os.path.normcase(str(r9_bak)) in paths_found
    assert os.path.normcase(str(r9_live)) not in paths_found

    # Verify auto_ai uses hard delete even for stale_binary (default_delete_mode == "recycle")
    claude_old_norm = os.path.normcase(str(claude_vers / "2.1.316"))
    old_claude = next(
        it for it in res.items if os.path.normcase(it.path) == claude_old_norm
    )
    assert old_claude.default_delete_mode == "recycle"
    plan = aa.plan_agent_clean(
        {old_claude.node_id: old_claude},
        [old_claude.node_id],
        delete_mode="auto_ai",
        settings=Settings(size_on_disk=False),
        ai_verdicts={
            old_claude.node_id: {
                "verdict": "safe_clean",
                "backend_used": "9router",
                "confidence": 95,
                "guard_clamped": False,
            }
        },
    )
    assert len(plan.runnable) == 1
    assert plan.runnable[0].delete_mode == "hard"

