"""Tests for AI Model & Agent-Assisted Brain Advisor, Win32 fast kernel, and expanded targets."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from adc.engine import agent_analyzer as aa
from adc.engine import ai_advisor as adv
from adc.engine import duplicates, fsutil, scanner, targets
from adc.engine.jobs import CancelToken
from adc.engine.resolvers import Resolution
from adc.engine.sweeper import rule_for
from adc.shell.bridge import Bridge


def _write(path: Path, text: str, *, hours_ago: float = 48.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    ts = time.time() - hours_ago * 3600.0
    os.utime(path, (ts, ts))
    return path


def _make_artifact(
    path: Path,
    *,
    agent: str = "antigravity",
    kind: str = "session_transcript",
    name: str = "Test Brain",
    is_active: bool = False,
    is_protected: bool = False,
    workspace_exists: bool | None = True,
    bloat_ratio: float = 0.2,
    knowledge_ratio: float = 0.2,
    score: int = 50,
    recommendation: str = "review",
) -> aa.AgentArtifact:
    total = 100_000
    gen = int(total * bloat_ratio)
    know = int(total * knowledge_ratio)
    prof = aa.ContentProfile(
        total_bytes=total,
        logical_bytes=total,
        on_disk_bytes=total,
        files=5,
        dirs=1,
        generated_bytes=gen,
        knowledge_bytes=know,
        transcript_bytes=max(0, total - gen - know),
        latest_mtime=time.time() - 72 * 3600.0,
        oldest_mtime=time.time() - 96 * 3600.0,
    )
    return aa.AgentArtifact(
        node_id="aabbccddeeff",
        agent=agent,
        agent_label=aa.AGENT_LABELS.get(agent, agent),
        name=name,
        path=str(path),
        volume="E",
        kind=kind,
        size=total,
        logical_size=total,
        files=5,
        mtime=prof.latest_mtime,
        age_hours=72.0,
        profile=prof,
        is_active=is_active,
        is_subagent=(kind == "subagent_session"),
        is_protected=is_protected,
        workspace_path=str(path.parent / "ws"),
        workspace_exists=workspace_exists,
        session_id="11111111-2222-3333-4444-555555555555",
        session_base_dir=str(path.parent),
        score=score,
        recommendation=recommendation,
        default_delete_mode="hard" if kind == "generated_bloat" else "recycle",
        signals=(),
        reason_vi="Lý do mẫu",
        reason_en="Sample reason",
    )


# ---------------------------------------------------------------------------
# Secret redaction & URL validation
# ---------------------------------------------------------------------------


def test_redact_secrets_scrubs_keys_tokens_jwts_and_passwords() -> None:
    fake_oai = "sk-" + "proj-abcdefghijklmnopqrstuvwxyz123456"
    fake_ghp = "ghp_" + "1234567890abcdef" + "1234567890abcdef1234"
    fake_goog = "AIza" + "SyD1234567890abcdefghijkLMNOPQRSTUV"
    fake_aws = "AKIA" + "IOSFODNN7EXAMPLE"
    pem_head = "-----BEGIN RSA " + "PRIVATE KEY-----"
    pem_tail = "-----END RSA " + "PRIVATE KEY-----"
    sample = (
        f"OPENAI_API_KEY={fake_oai}\n"
        f"gh: {fake_ghp}\n"
        f"google: {fake_goog}\n"
        f"aws: {fake_aws}\n"
        "Authorization: Bearer superSecretBearerTokenValue999\n"
        "jwt: eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c\n"
        "password: mySuperPassword123\n"
        f"{pem_head}\nMIIEowIBAAKCAQEAtest\n{pem_tail}\n"
    )
    redacted, hits = adv.redact_secrets(sample)

    assert hits >= 7
    assert fake_oai[:8] not in redacted
    assert fake_ghp[:10] not in redacted
    assert fake_goog[:7] not in redacted
    assert fake_aws not in redacted
    assert "superSecretBearerTokenValue999" not in redacted
    assert "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c" not in redacted
    assert "mySuperPassword123" not in redacted
    assert "MIIEowIBAAKCAQEAtest" not in redacted


def test_advisor_config_rejects_non_http_endpoints_and_clamps_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path / "adc-data"))
    cfg = adv.update_advisor_config(
        {
            "backend": "ollama",
            "endpoint": "file:///C:/Windows/win.ini",
            "timeout_s": 9999,
            "max_batch": 999,
        }
    )
    assert cfg.backend == "ollama"
    assert cfg.endpoint == ""
    assert cfg.timeout_s == adv.MAX_TIMEOUT_S
    assert cfg.max_batch == adv.MAX_MAX_BATCH

    cfg2 = adv.update_advisor_config(
        {"endpoint": "http://127.0.0.1:11434/", "model": "qwen2.5:7b"}
    )
    assert cfg2.endpoint == "http://127.0.0.1:11434"
    assert cfg2.model == "qwen2.5:7b"
    assert adv.load_advisor_config() == cfg2


# ---------------------------------------------------------------------------
# Read-only evidence extraction & deep semantic verdicts
# ---------------------------------------------------------------------------


def test_evidence_extraction_reads_markdown_tasks_jsonl_and_redacts_secrets(tmp_path: Path) -> None:
    brain = tmp_path / "brain_one"
    fake_live = "sk-" + "live-secretvalue1234567890abcdef"
    _write(
        brain / "task.md",
        "# Refactor Search Pipeline\n- [x] Build index\n- [x] Add tests\n- [ ] Deploy\n"
        f"token={fake_live}\n",
    )
    _write(
        brain / "events.jsonl",
        json.dumps({"prompt": "Refactor the search indexing module safely"}) + "\n",
    )
    art = _make_artifact(brain, kind="session_transcript", name="Refactor Search")
    ev = adv.extract_artifact_evidence(art)

    assert "Refactor Search Pipeline" in ev.doc_headings
    assert ev.checklist_done == 2
    assert ev.checklist_open == 1
    assert ev.redacted_secrets_count >= 1
    assert fake_live[:19] not in ev.transcript_preview
    assert "Refactor the search indexing module safely" in ev.transcript_preview


def test_dynamic_installed_agent_discovery_lists_only_present_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery detects all installed Agent CLIs dynamically without fixed offline clutter."""
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path / "adc-data"))
    adv.clear_backend_probe_cache()

    fake_home = tmp_path / "home"
    fake_appdata = tmp_path / "roaming"
    fake_local = tmp_path / "local"
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setenv("PATH", "")

    # Install 4 agents across different standard Windows directories + 1 custom CLI
    agy_cmd = fake_appdata / "npm" / "agy.cmd"
    kiro_exe = fake_local / "Kiro-Cli" / "kiro-cli.exe"
    qoder_exe = fake_home / ".qoder" / "bin" / "qodercli" / "qodercli.exe"
    grok_exe = fake_home / ".grok" / "bin" / "grok.exe"
    custom_exe = tmp_path / "my-agent.exe"
    for p in (agy_cmd, kiro_exe, qoder_exe, grok_exe, custom_exe):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("stub", encoding="utf-8")

    monkeypatch.setattr(adv.shutil, "which", lambda *_a, **_k: None)

    cfg = adv.AdvisorConfig(custom_cli=str(custom_exe))
    found = adv.discover_backends(cfg, probe_network=False, refresh=True)
    ids = [b.id for b in found]

    assert ids == ["agy", "kiro", "qoder", "grok", "custom_cli"]
    assert all(b.available for b in found)
    assert "heuristic_deep" not in ids
    assert "auto" not in ids
    assert "claude" not in ids
    assert adv.resolve_selected_backend(cfg, found) == "agy"

    # Legacy alias normalization & stale heuristic_deep migration
    migrated = adv.AdvisorConfig.from_dict({"backend": "heuristic_deep"})
    assert migrated.backend == ""
    migrated_auto = adv.AdvisorConfig.from_dict({"backend": "auto"})
    assert migrated_auto.backend == ""
    legacy_claude = adv.AdvisorConfig.from_dict({"backend": "claude_cli"})
    assert legacy_claude.backend == "claude"
    legacy_codex = adv.AdvisorConfig.from_dict({"backend": "codex_cli"})
    assert legacy_codex.backend == "codex"


def test_agent_cli_adapters_build_readonly_args_and_temp_file_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify verified non-interactive argv & Zero-Disk-C temp file cleanup across agents."""
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path / "adc-data"))
    d = tmp_path / "agent_brain"
    _write(d / "step.log", "completed step log")
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=1.0, knowledge_ratio=0.0)

    verdict_body = json.dumps(
        {
            "items": [
                {
                    "node_id": art.node_id,
                    "verdict": "safe_clean",
                    "confidence": 93,
                    "risk_level": "low",
                    "summary_vi": "Log tự sinh đã hoàn tất.",
                    "summary_en": "Completed generated log.",
                    "prediction_vi": "Xoá an toàn.",
                    "prediction_en": "Safe deletion.",
                    "action_vi": "Dọn ngay.",
                    "action_en": "Clean now.",
                }
            ]
        }
    )

    seen_calls: list[tuple[str, list[str], str]] = []
    seen_prompt_files: list[Path] = []

    monkeypatch.setattr(
        adv,
        "_locate_agent_binary",
        lambda spec, _sp: rf"C:\fake\{spec.id}.exe",
    )

    def fake_exec(
        argv: list[str], prompt: str, *, timeout_s: float, cancel_event: Any = None
    ) -> tuple[int, str, str]:
        assert timeout_s > 0
        if "--prompt-file" in argv:
            pfile = Path(argv[argv.index("--prompt-file") + 1])
            assert pfile.is_file()
            assert str(tmp_path / "adc-data") in str(pfile)
            assert art.node_id in pfile.read_text(encoding="utf-8")
            seen_prompt_files.append(pfile)
        seen_calls.append((argv[0], list(argv), prompt))
        return 0, verdict_body, ""

    monkeypatch.setattr(adv, "_exec_cli_process", fake_exec)

    for backend_id in ("agy", "claude", "codex", "copilot", "kiro", "qoder", "grok"):
        res = adv.advise_artifacts([art], backend_override=backend_id)
        assert res.backend_used == backend_id
        assert res.verdicts[art.node_id].verdict == "safe_clean"

    by_exe = {exe: (argv, stdin_txt) for exe, argv, stdin_txt in seen_calls}
    assert "--disable-slash-commands" in by_exe[r"C:\fake\agy.exe"][0]
    assert "--model" in by_exe[r"C:\fake\agy.exe"][0]
    assert "gemini-4-hydrogen-low" in by_exe[r"C:\fake\agy.exe"][0]
    assert "--print" not in by_exe[r"C:\fake\agy.exe"][0]
    assert art.node_id in by_exe[r"C:\fake\agy.exe"][1]

    assert "--effort" in by_exe[r"C:\fake\claude.exe"][0]
    assert "low" in by_exe[r"C:\fake\claude.exe"][0]
    assert 'model_reasoning_effort="low"' in by_exe[r"C:\fake\codex.exe"][0]

    assert "--available-tools" in by_exe[r"C:\fake\copilot.exe"][0]
    assert "none" in by_exe[r"C:\fake\copilot.exe"][0]
    assert art.node_id in by_exe[r"C:\fake\copilot.exe"][1]

    assert "--no-interactive" in by_exe[r"C:\fake\kiro.exe"][0]
    assert "--trust-tools=" in by_exe[r"C:\fake\kiro.exe"][0]

    assert "--no-session-persistence" in by_exe[r"C:\fake\qoder.exe"][0]
    assert "--tools" in by_exe[r"C:\fake\qoder.exe"][0]

    assert "--disable-web-search" in by_exe[r"C:\fake\grok.exe"][0]
    assert "--prompt-file" in by_exe[r"C:\fake\grok.exe"][0]
    assert by_exe[r"C:\fake\grok.exe"][1] == ""
    assert len(seen_prompt_files) == 1
    assert not seen_prompt_files[0].exists(), "grok temp prompt file must be unlinked in finally"


# ---------------------------------------------------------------------------
# Hard Safety Guardrails (LLM can NEVER bypass Guard / Active / Dirty Git)
# ---------------------------------------------------------------------------


def test_safety_guardrails_clamp_unsafe_llm_verdicts(tmp_path: Path) -> None:
    d = tmp_path / "guard_test"
    _write(d / "plan.md", "# Important Plan\n- [ ] Unfinished critical work\n")
    unsafe_llm = adv.AiVerdict(
        node_id="aabbccddeeff",
        verdict="safe_clean",
        confidence=99,
        risk_level="low",
        summary_vi="Model nói xoá được",
        summary_en="Model claims safe",
        prediction_vi="Không sao",
        prediction_en="No impact",
        action_vi="Xoá ngay",
        action_en="Delete now",
        backend_used="claude_cli",
        model_used="claude-default",
    )

    # 1. Active session -> clamped to keep
    ev_active = adv.extract_artifact_evidence(_make_artifact(d, is_active=True))
    clamped_active = adv.apply_safety_guardrails(unsafe_llm, ev_active)
    assert clamped_active.verdict == "keep"
    assert clamped_active.guard_clamped is True

    # 2. Protected path -> clamped to keep
    ev_prot = adv.extract_artifact_evidence(_make_artifact(d, is_protected=True))
    clamped_prot = adv.apply_safety_guardrails(unsafe_llm, ev_prot)
    assert clamped_prot.verdict == "keep"
    assert clamped_prot.guard_clamped is True

    # 3. Open tasks on non-bloat session -> downgraded to review
    ev_open = adv.extract_artifact_evidence(_make_artifact(d, kind="session_transcript"))
    clamped_open = adv.apply_safety_guardrails(unsafe_llm, ev_open)
    assert clamped_open.verdict == "review"
    assert clamped_open.guard_clamped is True

    # 4. Dirty git worktree -> clamped to keep
    ev_dirty = adv.ArtifactEvidence(
        node_id="aabbccddeeff",
        agent="codex",
        agent_label="OpenAI Codex",
        name="wt-feature",
        kind="worktree",
        size=50_000,
        files=10,
        age_hours=200.0,
        workspace_path=None,
        workspace_exists=None,
        is_active=False,
        is_subagent=False,
        is_protected=False,
        heuristic_score=65,
        heuristic_recommendation="review",
        signals=(),
        bloat_ratio=0.1,
        knowledge_ratio=0.1,
        binary_ratio=0.0,
        git_dirty=True,
    )
    clamped_dirty = adv.apply_safety_guardrails(unsafe_llm, ev_dirty)
    assert clamped_dirty.verdict == "keep"
    assert clamped_dirty.guard_clamped is True


# ---------------------------------------------------------------------------
# Multi-Backend Integration (Ollama, Claude CLI, Codex CLI, Graceful Fallback)
# ---------------------------------------------------------------------------


def test_ollama_backend_parses_structured_json_and_applies_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "ol_brain"
    _write(d / "log.txt", "finished run")
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=0.95, knowledge_ratio=0.0)

    def fake_post(url: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        assert url.endswith("/api/chat")
        assert payload["model"] == "qwen2.5:7b"
        return {
            "message": {
                "content": json.dumps(
                    {
                        "items": [
                            {
                                "node_id": art.node_id,
                                "verdict": "safe_clean",
                                "confidence": 94,
                                "risk_level": "low",
                                "summary_vi": "Log tự sinh từ phiên đã kết thúc.",
                                "summary_en": "Generated log from finished session.",
                                "prediction_vi": "Xoá không ảnh hưởng mã nguồn.",
                                "prediction_en": "Safe deletion with no code impact.",
                                "action_vi": "Nên xoá ngay.",
                                "action_en": "Safe to delete.",
                            }
                        ]
                    }
                )
            }
        }

    monkeypatch.setattr(adv, "_http_post_json", fake_post)
    res = adv.advise_artifacts(
        [art],
        backend_override="ollama",
        model_override="qwen2.5:7b",
        endpoint_override="http://127.0.0.1:11434",
    )

    assert res.backend_used == "ollama"
    assert res.model_used == "qwen2.5:7b"
    assert res.fallback_reason is None
    v = res.verdicts[art.node_id]
    assert v.verdict == "safe_clean"
    assert v.confidence == 94
    assert v.guard_clamped is False


def test_claude_cli_invoked_strictly_readonly_and_ephemeral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "cl_brain"
    _write(d / "walkthrough.md", "# Done\nAll verified.")
    art = _make_artifact(d, kind="session_transcript", knowledge_ratio=0.1, bloat_ratio=0.7)
    captured_argv: list[str] = []

    monkeypatch.setattr(
        adv,
        "_locate_agent_binary",
        lambda spec, _sp: r"C:\fake\claude.exe" if spec.id == "claude" else None,
    )

    def fake_exec(
        argv: list[str], prompt: str, *, timeout_s: float
    ) -> tuple[int, str, str]:
        captured_argv.extend(argv)
        assert timeout_s > 0
        body = (
            "```json\n"
            + json.dumps(
                {
                    "items": [
                        {
                            "node_id": art.node_id,
                            "verdict": "review",
                            "confidence": 81,
                            "risk_level": "medium",
                            "summary_vi": "Bản walkthrough hoàn tất.",
                            "summary_en": "Completed walkthrough.",
                            "prediction_vi": "Mất ghi chú walkthrough cũ.",
                            "prediction_en": "Removes old walkthrough notes.",
                            "action_vi": "Xem nhanh trước khi xoá.",
                            "action_en": "Quick review before removing.",
                        }
                    ]
                }
            )
            + "\n```"
        )
        return 0, body, ""

    monkeypatch.setattr(adv, "_exec_cli_process", fake_exec)
    res = adv.advise_artifacts([art], backend_override="claude")

    assert "--no-session-persistence" in captured_argv
    assert "--tools" in captured_argv
    assert "" in captured_argv
    assert "--strict-mcp-config" in captured_argv
    assert res.backend_used == "claude"
    assert res.backend_label_en == "Claude Code"
    assert res.verdicts[art.node_id].verdict == "review"
    assert res.verdicts[art.node_id].confidence == 81


def test_user_selected_agent_runs_exclusively_without_cascading_or_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selecting codex runs ONLY codex; failures raise AdvisorBackendError with zero fallback."""
    d = tmp_path / "strict_agent"
    _write(d / "step.log", "finished")
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=0.95, knowledge_ratio=0.0)
    tried: list[str] = []

    def fake_cli(
        backend_id: str,
        prompt: str,
        *,
        model: str,
        timeout_s: float,
        custom_cli: str = "",
        cancel_event: Any = None,
    ) -> tuple[str, str]:
        tried.append(backend_id)
        if backend_id == "claude":
            raise TimeoutError("claude timed out")
        return (
            json.dumps(
                {
                    "items": [
                        {
                            "node_id": art.node_id,
                            "verdict": "safe_clean",
                            "confidence": 92,
                            "risk_level": "low",
                            "summary_vi": "Codex xác nhận log thừa.",
                            "summary_en": "Codex confirmed generated bloat.",
                            "prediction_vi": "Xoá an toàn.",
                            "prediction_en": "Safe deletion.",
                            "action_vi": "Xoá ngay.",
                            "action_en": "Clean now.",
                        }
                    ]
                }
            ),
            "codex-default",
        )

    monkeypatch.setattr(adv, "_run_agent_cli", fake_cli)

    # 1. Selecting codex runs strictly codex
    res = adv.advise_artifacts([art], backend_override="codex")
    assert tried == ["codex"]
    assert res.backend_used == "codex"
    assert res.backend_label_en == "OpenAI Codex"
    assert res.verdicts[art.node_id].verdict == "safe_clean"

    # 2. Selecting claude when claude times out raises AdvisorBackendError (NO silent fallback!)
    tried.clear()
    with pytest.raises(adv.AdvisorBackendError) as exc_info:
        adv.advise_artifacts([art], backend_override="claude")
    assert tried == ["claude"]
    assert exc_info.value.code == "advisor_failed"
    assert exc_info.value.backend_id == "claude"
    assert "timed out" in exc_info.value.detail

    # 3. Removed legacy heuristic_deep is rejected cleanly
    with pytest.raises(adv.AdvisorBackendError) as legacy_err:
        adv.advise_artifacts([art], backend_override="heuristic_deep")
    assert legacy_err.value.code == "advisor_failed"

    # 4. Zero installed agents raises no_agent_installed
    monkeypatch.setattr(adv, "discover_backends", lambda *a, **k: ())
    with pytest.raises(adv.AdvisorBackendError) as none_err:
        adv.advise_artifacts([art], config=adv.AdvisorConfig(backend=""))
    assert none_err.value.code == "no_agent_installed"


def test_exec_cli_process_terminates_cleanly_on_timeout() -> None:
    t0 = time.perf_counter()
    with pytest.raises(TimeoutError):
        adv._exec_cli_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            "ping",
            timeout_s=0.3,
        )
    elapsed = time.perf_counter() - t0
    assert elapsed < 5.0, f"timeout cleanup hung for {elapsed:.2f}s"


def test_exec_cli_process_terminates_immediately_on_cancel() -> None:
    cancel_ev = threading.Event()
    timer = threading.Timer(0.15, cancel_ev.set)
    timer.start()
    t0 = time.perf_counter()
    try:
        with pytest.raises(adv.AdvisorCancelledError):
            adv._exec_cli_process(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                "ping",
                timeout_s=30.0,
                cancel_event=cancel_ev,
            )
    finally:
        timer.cancel()
    elapsed = time.perf_counter() - t0
    assert elapsed < 4.0, f"cancel cleanup took too long: {elapsed:.2f}s"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows .cmd process-tree test")
def test_exec_cli_process_kills_cmd_grandchild_even_without_taskkill_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling a .CMD shim kills nested child processes even when PATH omits taskkill."""
    child_py = tmp_path / "sleep_child.py"
    pid_file = tmp_path / "child.pid"
    child_py.write_text(
        "import os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='ascii')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    shim = tmp_path / "agent_shim.cmd"
    shim.write_text(
        f'@echo off\r\n"{sys.executable}" "{child_py}" "{pid_file}"\r\n',
        encoding="ascii",
    )

    orig_which = adv.shutil.which
    monkeypatch.setattr(
        adv.shutil,
        "which",
        lambda name: None if name == "taskkill" else orig_which(name),
    )

    cancel_ev = threading.Event()

    def _fire_when_spawned() -> None:
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text(encoding="ascii").strip():
                break
            time.sleep(0.04)
        cancel_ev.set()

    trigger = threading.Thread(target=_fire_when_spawned, daemon=True)
    trigger.start()
    t0 = time.perf_counter()
    with pytest.raises(adv.AdvisorCancelledError):
        adv._exec_cli_process([str(shim)], "ping", timeout_s=15.0, cancel_event=cancel_ev)
    elapsed = time.perf_counter() - t0
    assert elapsed < 4.0, f".cmd shim cancel took {elapsed:.2f}s"
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="ascii").strip())
    tasklist_exe = orig_which("tasklist") or str(
        Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "tasklist.exe"
    )
    chk = subprocess.run(
        [tasklist_exe, "/FI", f"PID eq {child_pid}", "/NH"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert str(child_pid) not in chk.stdout, f"orphaned grandchild PID {child_pid} still alive!"


def test_advise_artifacts_cancel_stops_without_cascading_or_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "cancel_brain"
    _write(d / "step.log", "finished")
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=1.0, knowledge_ratio=0.0)

    # 1. Already-cancelled event returns immediately before invoking any backend
    pre_ev = threading.Event()
    pre_ev.set()
    pre_res = adv.advise_artifacts([art], backend_override="claude", cancel_event=pre_ev)
    assert pre_res.cancelled is True
    assert pre_res.backend_used == "cancelled"
    assert pre_res.verdicts == {}
    assert pre_res.as_dict()["cancelled"] is True
    assert pre_res.as_dict()["analyzed_count"] == 0

    # 2. Mid-flight cancel aborts the selected agent immediately with zero fallback
    tried: list[str] = []
    monkeypatch.setattr(
        adv,
        "_locate_agent_binary",
        lambda spec, _sp: sys.executable if spec.id == "claude" else None,
    )

    orig_exec = adv._exec_cli_process

    def slow_exec(
        argv: list[str],
        prompt: str,
        *,
        timeout_s: float,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, str, str]:
        tried.append("claude")
        return orig_exec(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            prompt,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
        )

    monkeypatch.setattr(adv, "_exec_cli_process", slow_exec)

    mid_ev = threading.Event()
    timer = threading.Timer(0.15, mid_ev.set)
    timer.start()
    t0 = time.perf_counter()
    try:
        mid_res = adv.advise_artifacts([art], backend_override="claude", cancel_event=mid_ev)
    finally:
        timer.cancel()
    elapsed = time.perf_counter() - t0
    assert elapsed < 4.0
    assert mid_res.cancelled is True
    assert mid_res.backend_used == "cancelled"
    assert mid_res.verdicts == {}
    assert tried == ["claude"], f"cancel must not invoke any other backend: {tried}"


def test_http_backend_aborts_immediately_on_cancel(tmp_path: Path) -> None:
    d = tmp_path / "http_cancel"
    _write(d / "step.log", "completed")
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=1.0, knowledge_ratio=0.0)
    release_server = threading.Event()

    class _SlowHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            release_server.wait(timeout=10.0)
            with contextlib.suppress(OSError):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"models":[{"name":"qwen2.5:7b"}]}')

        def do_POST(self) -> None:
            release_server.wait(timeout=10.0)
            with contextlib.suppress(OSError):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

    # 1. Cancel during blocking POST (inference before headers) must abort & close socket
    server = HTTPServer(("127.0.0.1", 0), _SlowHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cancel_ev = threading.Event()
    timer = threading.Timer(0.15, cancel_ev.set)
    timer.start()
    t0 = time.perf_counter()
    try:
        res = adv.advise_artifacts(
            [art],
            backend_override="ollama",
            model_override="qwen2.5:7b",
            endpoint_override=f"http://127.0.0.1:{port}",
            cancel_event=cancel_ev,
        )
        time.sleep(0.1)
        dangling = [
            th.name for th in threading.enumerate() if th.name == "adc-ai-http" and th.is_alive()
        ]
    finally:
        timer.cancel()
        release_server.set()
        server.shutdown()
        server.server_close()

    elapsed = time.perf_counter() - t0
    assert elapsed < 4.0, f"HTTP POST cancel took {elapsed:.2f}s"
    assert res.cancelled is True
    assert res.backend_used == "cancelled"
    assert res.verdicts == {}
    assert dangling == [], f"HTTP cancel leaked dangling worker threads: {dangling}"

    # 2. Cancel during slow GET /api/tags model probe (model="") must ALSO abort immediately
    release_server.clear()
    server2 = HTTPServer(("127.0.0.1", 0), _SlowHandler)
    port2 = server2.server_address[1]
    thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
    thread2.start()
    cancel_ev2 = threading.Event()
    timer2 = threading.Timer(0.15, cancel_ev2.set)
    timer2.start()
    t1 = time.perf_counter()
    try:
        res2 = adv.advise_artifacts(
            [art],
            backend_override="ollama",
            model_override="",
            endpoint_override=f"http://127.0.0.1:{port2}",
            cancel_event=cancel_ev2,
        )
    finally:
        timer2.cancel()
        release_server.set()
        server2.shutdown()
        server2.server_close()

    elapsed2 = time.perf_counter() - t1
    assert elapsed2 < 1.8, f"HTTP GET probe cancel took {elapsed2:.2f}s"
    assert res2.cancelled is True
    assert res2.backend_used == "cancelled"


def test_backend_failure_surfaces_explicit_advisor_error_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "fb_brain"
    _write(d / "events.jsonl", '{"prompt":"test"}\n')
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=0.95, knowledge_ratio=0.0)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("timed out")

    monkeypatch.setattr(adv, "_run_ollama", boom)
    with pytest.raises(adv.AdvisorBackendError) as exc_info:
        adv.advise_artifacts([art], backend_override="ollama", model_override="llama3")

    assert exc_info.value.code == "advisor_failed"
    assert exc_info.value.backend_id == "ollama"
    assert "timed out" in exc_info.value.detail


# ---------------------------------------------------------------------------
# Bridge RPC contract (SEC-02 opaque handles only)
# ---------------------------------------------------------------------------


def test_bridge_agent_advisor_rpcs_enforce_opaque_handles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path / "adc-data"))
    b = Bridge()

    # Status works cleanly with 0 args and returns selected_backend + available backends only
    st = b.agent_advisor_status()
    assert st["ok"] is True
    assert "config" in st["data"]
    assert "selected_backend" in st["data"]
    assert "backends" in st["data"]
    assert all(item["available"] is True for item in st["data"]["backends"])
    assert all(item["id"] not in ("heuristic_deep", "auto") for item in st["data"]["backends"])

    # Rejects raw path injection (SEC-02)
    bad = b.agent_advise([r"C:\Windows\System32"])
    assert bad["ok"] is False
    assert bad["error"]["code"] == "bad_input"

    # Rejects unknown opaque handle
    stale = b.agent_advise(["abcdef123456"])
    assert stale["ok"] is False
    assert stale["error"]["code"] == "unknown_node"

    # Populate a real artifact and run user-selected agent through Bridge
    d = tmp_path / "bridge_brain"
    _write(d / "step.log", "generated output" * 100)
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=1.0, knowledge_ratio=0.0)
    b._agent_artifacts[art.node_id] = art

    def fake_run_cli(
        backend_id: str,
        prompt: str,
        *,
        model: str,
        timeout_s: float,
        custom_cli: str = "",
        cancel_event: Any = None,
    ) -> tuple[str, str]:
        return (
            json.dumps(
                {
                    "items": [
                        {
                            "node_id": art.node_id,
                            "verdict": "safe_clean",
                            "confidence": 94,
                            "risk_level": "low",
                            "summary_vi": "Log tự sinh đã xong.",
                            "summary_en": "Finished generated log.",
                            "prediction_vi": "Xoá an toàn.",
                            "prediction_en": "Safe deletion.",
                            "action_vi": "Xoá ngay.",
                            "action_en": "Delete now.",
                        }
                    ]
                }
            ),
            f"{backend_id}-default",
        )

    monkeypatch.setattr(adv, "_run_agent_cli", fake_run_cli)

    ok = b.agent_advise([art.node_id], backend="agy")
    assert ok["ok"] is True
    assert ok["data"]["backend_used"] == "agy"
    assert ok["data"]["analyzed_count"] == 1
    assert ok["data"]["verdicts"][art.node_id]["verdict"] == "safe_clean"

    # Failing selected agent surfaces BridgeError('advisor_failed'), never silent fallback
    monkeypatch.setattr(
        adv, "_run_agent_cli", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("auth required"))
    )
    err = b.agent_advise([art.node_id], backend="qoder")
    assert err["ok"] is False
    assert err["error"]["code"] == "advisor_failed"
    assert "Qoder CLI" in err["error"]["message_en"]
    assert "auth required" in err["error"]["message_en"]


# ---------------------------------------------------------------------------
# Win32 Fast Kernel parity & Expanded Non-AI Targets / Sweeper Rules
# ---------------------------------------------------------------------------


def test_fast_walker_matches_scandir_and_cache_works(tmp_path: Path) -> None:
    root = tmp_path / "walk_parity"
    (root / "a" / "nested").mkdir(parents=True)
    (root / "b").mkdir(parents=True)
    (root / "a" / "f1.bin").write_bytes(b"1" * 1234)
    (root / "a" / "nested" / "f2.bin").write_bytes(b"2" * 5678)
    (root / "b" / "f3.bin").write_bytes(b"3" * 9012)

    cache = fsutil.ScanCache(":memory:")
    r1 = fsutil.walk_size(root, cancel=CancelToken(), size_on_disk=False, cache=cache)
    r2 = fsutil.walk_size(root, cancel=CancelToken(), size_on_disk=False, cache=cache)

    assert r1.files == 3
    assert r1.dirs == 3
    assert r1.logical == 1234 + 5678 + 9012
    assert r1.cached is False
    assert r2.cached is True
    assert r2.size == r1.size
    assert r2.files == r1.files

    iter_items = list(fsutil.fast_iter_files(str(root)))
    assert len(iter_items) == 3
    assert sum(item[2] for item in iter_items) == r1.logical


def test_redact_secrets_scrubs_json_quoted_and_vendor_tokens() -> None:
    stripe_tok = "sk_" + "live_1234567890abcdef123456"
    slack_tok = "xoxb" + "-123456789012-123456789012-abcdefghijklmnop"
    hf_tok = "hf_" + "abcdefghijklmnopqrstuvwxyz123456"
    samples = [
        '{"api_key": "mySuperSecretKey123456"}',
        '{"password": "myJsonPassword999"}',
        '{"access_token": "tok_abc1234567890xyz"}',
        f'{{"OPENAI_API_KEY": "{stripe_tok}"}}',
        f'{{"slack": "{slack_tok}"}}',
        f'{{"hf": "{hf_tok}"}}',
        '{"token": "plainSecretToken987654"}',
    ]
    for raw in samples:
        out, hits = adv.redact_secrets(raw)
        assert hits >= 1, f"failed to redact {raw}"
        assert out != raw
    assert "mySuperSecretKey123456" not in adv.redact_secrets(samples[0])[0]
    assert "myJsonPassword999" not in adv.redact_secrets(samples[1])[0]
    assert "tok_abc1234567890xyz" not in adv.redact_secrets(samples[2])[0]
    assert stripe_tok[:14] not in adv.redact_secrets(samples[3])[0]
    assert slack_tok[:17] not in adv.redact_secrets(samples[4])[0]
    assert hf_tok[:13] not in adv.redact_secrets(samples[5])[0]
    assert "plainSecretToken987654" not in adv.redact_secrets(samples[6])[0]


def test_safety_guardrails_clamp_review_on_dirty_worktree_and_knowledge_store(
    tmp_path: Path,
) -> None:
    d = tmp_path / "ks_dir"
    _write(d / "architecture.md", "# Core System Architecture\nCritical notes.")
    review_llm = adv.AiVerdict(
        node_id="aabbccddeeff",
        verdict="review",
        confidence=75,
        risk_level="medium",
        summary_vi="Model nói xem xét",
        summary_en="Model says review",
        prediction_vi="Có thể mất",
        prediction_en="May lose data",
        action_vi="Xem xét",
        action_en="Review",
        backend_used="claude_cli",
        model_used="claude-default",
    )

    # 1. Dirty git worktree with LLM 'review' MUST clamp to 'keep'
    ev_dirty = adv.ArtifactEvidence(
        node_id="aabbccddeeff",
        agent="codex",
        agent_label="OpenAI Codex",
        name="wt-dirty",
        kind="worktree",
        size=50_000,
        files=5,
        age_hours=200.0,
        workspace_path=None,
        workspace_exists=None,
        is_active=False,
        is_subagent=False,
        is_protected=False,
        heuristic_score=20,
        heuristic_recommendation="keep",
        signals=(),
        bloat_ratio=0.0,
        knowledge_ratio=0.1,
        binary_ratio=0.0,
        git_dirty=True,
    )
    clamped_dirty = adv.apply_safety_guardrails(review_llm, ev_dirty)
    assert clamped_dirty.verdict == "keep"
    assert clamped_dirty.guard_clamped is True

    # 2. Curated knowledge_store with LLM 'review' or 'safe_clean' MUST clamp to 'keep'
    ev_ks = adv.extract_artifact_evidence(
        _make_artifact(d, kind="knowledge_store", knowledge_ratio=0.8, bloat_ratio=0.0)
    )
    clamped_ks = adv.apply_safety_guardrails(review_llm, ev_ks)
    assert clamped_ks.verdict == "keep"
    assert clamped_ks.guard_clamped is True


def test_discover_backends_routes_custom_endpoint_without_cache_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADC_AI_API_KEY", "test-ephemeral-key")
    adv.clear_backend_probe_cache()

    cfg_default = adv.AdvisorConfig(backend="", endpoint="http://127.0.0.1:19999/v1")
    b_default = adv.discover_backends(cfg_default, probe_network=False)
    oa_default = next(b for b in b_default if b.id == "openai_compat")
    assert oa_default.available is True

    cfg_oa = adv.AdvisorConfig(backend="openai_compat", endpoint="http://127.0.0.1:19999/v1")
    b_oa = adv.discover_backends(cfg_oa, probe_network=False)
    oa_direct = next(b for b in b_oa if b.id == "openai_compat")
    assert oa_direct.available is True


def test_parse_verdicts_does_not_fabricate_heuristic_entries_for_omitted_items(
    tmp_path: Path,
) -> None:
    d1 = tmp_path / "item_one"
    d2 = tmp_path / "item_two"
    _write(d1 / "step.log", "done 1")
    _write(d2 / "step.log", "done 2")
    a1 = _make_artifact(d1, kind="generated_bloat", bloat_ratio=1.0, knowledge_ratio=0.0)
    a2 = aa.AgentArtifact(
        **{**a1.__dict__, "node_id": "112233445566", "path": str(d2), "name": "Item Two"}
    )
    ev_map = {
        a1.node_id: adv.extract_artifact_evidence(a1),
        a2.node_id: adv.extract_artifact_evidence(a2),
    }
    raw = json.dumps(
        {
            "items": [
                {
                    "node_id": a1.node_id,
                    "verdict": "safe_clean",
                    "confidence": 90,
                    "risk_level": "low",
                    "summary_vi": "Mục 1 xong.",
                    "summary_en": "Item 1 done.",
                    "prediction_vi": "An toàn.",
                    "prediction_en": "Safe.",
                    "action_vi": "Dọn.",
                    "action_en": "Clean.",
                }
            ]
        }
    )
    parsed = adv._parse_verdicts_from_json(
        raw, ev_map, backend_used="agy", model_used="agy-default"
    )
    assert list(parsed.keys()) == [a1.node_id]
    assert a2.node_id not in parsed


def test_codex_jsonl_streaming_and_nested_worktree_and_agy_sibling_context(
    tmp_path: Path,
) -> None:
    # 1. Codex JSONL with >20 KB session_meta/developer boilerplate before real user prompt
    codex_file = tmp_path / "rollout-demo.jsonl"
    lines = [
        json.dumps({"type": "session_meta", "payload": {"instructions": "X" * 24_000}}),
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "You are Codex system prompt"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Fix payment webhook retry logic"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "Fixed webhook retries and verified tests."}
                    ],
                },
            }
        ),
    ]
    _write(codex_file, "\n".join(lines) + "\n")
    art_codex = _make_artifact(codex_file, agent="codex", kind="session_transcript")
    ev_codex = adv.extract_artifact_evidence(art_codex)
    assert "Fix payment webhook retry logic" in ev_codex.transcript_preview
    assert "Fixed webhook retries" in ev_codex.transcript_preview

    # 2. Codex abandoned node_modules-only worktree stub detected in evidence dossier
    stub_wt = tmp_path / "wt_stub"
    _write(stub_wt / "MyRepo" / "node_modules" / "pkg" / "index.js", "module.exports = 1;")
    art_stub = _make_artifact(stub_wt, agent="codex", kind="worktree", name="Worktree: stub")
    ev_stub = adv.extract_artifact_evidence(art_stub)
    assert ev_stub.worktree_stub is True
    assert ev_stub.prompt_dict()["worktree_stub"] is True

    # 3. Codex nested <hash>/<repo>/.git dirty worktree -> detected dirty and locked keep!
    git_exe = adv.shutil.which("git")
    if git_exe:
        nested_wt = tmp_path / "wt_nested"
        repo_dir = nested_wt / "myrepo"
        repo_dir.mkdir(parents=True)
        subprocess.run([git_exe, "-C", str(repo_dir), "init"], capture_output=True, check=False)
        (repo_dir / "uncommitted.py").write_text("print('wip')\n", encoding="utf-8")
        art_dirty = _make_artifact(nested_wt, agent="codex", kind="worktree", name="Worktree: 99")
        ev_dirty = adv.extract_artifact_evidence(art_dirty)
        assert ev_dirty.git_dirty is True

    # 4. Antigravity conversation .db enriches from sibling brain/<sid>/task.md + summaries DB
    agy_base = tmp_path / "agy_base"
    sid = "11111111-2222-3333-4444-555555555555"
    conv_db = agy_base / "conversations" / f"{sid}.db"
    _write(conv_db, "sqlite-placeholder")
    _write(agy_base / "brain" / sid / "task.md", "# Migrate Auth Tokens\n- [ ] Rotate keys\n")
    sum_db = agy_base / "conversation_summaries.db"
    with sqlite3.connect(sum_db) as con:
        con.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT, title TEXT, preview TEXT, step_count INT, status TEXT)"
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)",
            (
                sid,
                "Auth Token Migration",
                "Working on OAuth rotation",
                14,
                "CASCADE_RUN_STATUS_IDLE",
            ),
        )
    art_agy = aa.AgentArtifact(
        node_id="aabbccddeeff",
        agent="antigravity",
        agent_label="Antigravity (AGY)",
        name=f"Session: {sid}.db",
        path=str(conv_db),
        volume="E",
        kind="session_transcript",
        size=100_000,
        logical_size=100_000,
        files=1,
        mtime=time.time() - 72 * 3600.0,
        age_hours=72.0,
        profile=aa.ContentProfile(total_bytes=100_000, transcript_bytes=100_000, files=1),
        is_active=False,
        is_subagent=False,
        is_protected=False,
        workspace_path=None,
        workspace_exists=None,
        session_id=sid,
        session_base_dir=str(agy_base),
        score=50,
        recommendation="review",
        default_delete_mode="recycle",
        signals=(),
        reason_vi="Lý do",
        reason_en="Reason",
    )
    ev_agy = adv.extract_artifact_evidence(art_agy)
    assert "Auth Token Migration" in ev_agy.doc_headings
    assert ev_agy.checklist_open == 1
    assert "OAuth rotation" in ev_agy.transcript_preview


def test_real_local_http_ollama_and_openai_compat_end_to_end(tmp_path: Path) -> None:
    """Live local HTTP server test covering real TCP JSON wire protocol for Ollama + OpenAI."""
    d = tmp_path / "http_brain"
    _write(d / "step.log", "completed step log")
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=1.0, knowledge_ratio=0.0)
    verdict_json = json.dumps(
        {
            "items": [
                {
                    "node_id": art.node_id,
                    "verdict": "safe_clean",
                    "confidence": 96,
                    "risk_level": "low",
                    "summary_vi": "Log tự sinh qua HTTP thật.",
                    "summary_en": "Generated log via real HTTP.",
                    "prediction_vi": "Xoá an toàn.",
                    "prediction_en": "Safe delete.",
                    "action_vi": "Xoá ngay.",
                    "action_en": "Delete now.",
                }
            ]
        }
    )

    class _MockLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/api/tags":
                body = json.dumps({"models": [{"name": "qwen2.5:7b"}]}).encode()
            elif self.path.endswith("/models"):
                body = json.dumps({"data": [{"id": "local-gpt"}]}).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/api/chat":
                body = json.dumps({"message": {"content": verdict_json}}).encode()
            elif self.path.endswith("/chat/completions"):
                body = json.dumps(
                    {"choices": [{"message": {"content": verdict_json}}]}
                ).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), _MockLLMHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ol_res = adv.advise_artifacts(
            [art],
            backend_override="ollama",
            endpoint_override=f"http://127.0.0.1:{port}",
        )
        assert ol_res.backend_used == "ollama"
        assert ol_res.model_used == "qwen2.5:7b"
        assert ol_res.verdicts[art.node_id].verdict == "safe_clean"
        assert ol_res.verdicts[art.node_id].confidence == 96

        oa_res = adv.advise_artifacts(
            [art],
            backend_override="openai_compat",
            endpoint_override=f"http://127.0.0.1:{port}/v1",
        )
        assert oa_res.backend_used == "openai_compat"
        assert oa_res.model_used == "local-gpt"
        assert oa_res.verdicts[art.node_id].verdict == "safe_clean"
    finally:
        server.shutdown()
        server.server_close()


def test_scan_run_totals_thread_safe_and_fast_iter_respects_expired_token(
    tmp_path: Path,
) -> None:
    run = scanner.ScanRun(scanner.new_job(), ["t1"])
    run.apply_resolution("t1", Resolution.found(["C:\\a"], "test"))
    errors: list[Exception] = []
    done = threading.Event()

    def writer() -> None:
        for i in range(600):
            ltr = chr(ord("A") + (i % 10))
            run.absorb_walk(
                "t1",
                fsutil.WalkResult(
                    root=f"{ltr}:\\f{i}", logical=5, on_disk=5, files=1, measured_on_disk=True
                ),
            )
        done.set()

    def reader() -> None:
        while not done.is_set():
            try:
                t = run.totals()
                assert t["total_size"] >= 0
            except Exception as exc:
                errors.append(exc)
                break

    t_w = threading.Thread(target=writer)
    t_r = threading.Thread(target=reader)
    t_w.start()
    t_r.start()
    t_w.join()
    t_r.join()
    assert errors == []

    # Expired CancelToken stops fast_iter_files immediately
    (tmp_path / "f.bin").write_bytes(b"hello")
    expired = CancelToken(budget_s=0.0)
    assert list(fsutil.fast_iter_files(str(tmp_path), cancel=expired)) == []

    # Duplicates schema emits size/wasted_size/total_wasted consistently
    dup_dir = tmp_path / "dups"
    dup_dir.mkdir()
    payload = b"duplicate-content-" * 128
    (dup_dir / "a.bin").write_bytes(payload)
    (dup_dir / "b.bin").write_bytes(payload)
    dres = duplicates.find_duplicates(str(dup_dir), min_size_bytes=64).as_dict()
    assert dres["total_wasted"] == len(payload)
    assert dres["groups"][0]["size"] == len(payload)
    assert dres["groups"][0]["wasted_size"] == len(payload)


def test_expanded_non_ai_targets_and_sweeper_rules_are_registered() -> None:
    expected_new_targets = (
        "go_build_cache",
        "bun_cache",
        "deno_cache",
        "poetry_cache",
        "composer_cache",
        "chocolatey_cache",
        "electron_builder_cache",
        "dart_pub_cache",
        "typescript_cache",
        "firefox_caches",
        "brave_caches",
        "opera_caches",
        "vivaldi_caches",
        "visual_studio_cache",
        "vscode_crashpad",
        "jetbrains_logs",
        "zed_cache",
        "squirrel_temp",
        "spotify_cache",
        "teams_cache",
        "slack_cache",
        "telegram_cache",
        "obs_logs_cache",
        "outlook_new_cache",
        "winget_cache",
        "ms_store_cache",
        "directx_shader_cache",
        "gpu_shader_caches",
        "windows_defender_cache",
    )
    for tid in expected_new_targets:
        t = targets.find(tid)
        assert t is not None, f"missing non-AI target {tid}"
        assert t.risk is not targets.Risk.DANGEROUS

    # Critical safety assertions: never delete user virtualenvs, global CLI bins, or offline songs
    poetry_src = targets.by_id("poetry_cache").resolver.source.lower()
    assert "virtualenvs" not in poetry_src
    assert r"pypoetry\cache\artifacts" in poetry_src

    pub_src = targets.by_id("dart_pub_cache").resolver.source.lower()
    assert r"pub\cache\hosted" in pub_src
    assert not pub_src.endswith(r"pub\cache")

    spotify_src = targets.by_id("spotify_cache").resolver.source.lower()
    assert r"spotify\storage" not in spotify_src

    for rname in (
        ".svelte-kit",
        ".angular",
        ".vite",
        ".gradle",
        ".dart_tool",
        "coverage",
        ".tox",
        ".nox",
    ):
        assert rule_for(rname) is not None, f"missing sweeper rule {rname}"


def test_9router_autodetect_reads_pid_sqlite_and_executes_chat_and_responses_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """9Router auto-detects port, combos, models, in-memory key, and chat/responses fallback."""
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path / "adc-data"))
    fake_home = tmp_path / "home"
    fake_appdata = tmp_path / "roaming"
    fake_local = tmp_path / "local"
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(adv.shutil, "which", lambda *_a, **_k: None)
    adv.clear_session_api_keys()
    adv.clear_backend_probe_cache()

    d = tmp_path / "brain_9r"
    _write(d / "step.log", "completed generated bloat")
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=1.0, knowledge_ratio=0.0)

    seen_auth: list[str] = []
    seen_paths: list[str] = []
    fail_chat_once = {"flag": False}

    verdict_json = json.dumps(
        {
            "items": [
                {
                    "node_id": art.node_id,
                    "verdict": "safe_clean",
                    "confidence": 94,
                    "risk_level": "low",
                    "summary_vi": "Log tự sinh qua 9Router.",
                    "summary_en": "Generated log verified via 9Router.",
                    "prediction_vi": "Xoá an toàn.",
                    "prediction_en": "Safe delete.",
                    "action_vi": "Dọn ngay.",
                    "action_en": "Clean now.",
                }
            ]
        }
    )

    class _Mock9Router(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            seen_paths.append(self.path)
            seen_auth.append(self.headers.get("Authorization", ""))
            body = json.dumps(
                {
                    "data": [
                        {"id": "ag/gemini-3.8-flash-low"},
                        {"id": "cx/gpt-6-sol"},
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            seen_paths.append(self.path)
            seen_auth.append(self.headers.get("Authorization", ""))
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path.endswith("/chat/completions"):
                if fail_chat_once["flag"]:
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": f"<think>brief thought</think>\n{verdict_json}"
                                }
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.endswith("/responses"):
                body = json.dumps({"output_text": verdict_json}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _Mock9Router)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    try:
        r9_dir = fake_appdata / "9router"
        (r9_dir / "db").mkdir(parents=True, exist_ok=True)
        (r9_dir / "launcher.pid").write_text(
            json.dumps({"port": port, "exe": "node.exe"}), encoding="utf-8"
        )
        db_path = r9_dir / "db" / "data.sqlite"
        with contextlib.closing(sqlite3.connect(db_path)) as con:
            con.execute("CREATE TABLE apiKeys (id TEXT, key TEXT, isActive INTEGER, createdAt INT)")
            con.execute("CREATE TABLE combos (id TEXT, name TEXT, models TEXT)")
            con.execute("CREATE TABLE providerNodes (id TEXT, data TEXT)")
            con.execute(
                "CREATE TABLE usageHistory (id INT, provider TEXT, model TEXT, status TEXT)"
            )
            fake_r9_key = "sk-" + "9router-local-secret-999"
            con.execute(
                "INSERT INTO apiKeys VALUES ('k1', ?, 1, 100)",
                (fake_r9_key,),
            )
            con.execute("INSERT INTO combos VALUES ('c1', 'agy-flash-3.8-high', '[]')")
            con.execute(
                "INSERT INTO usageHistory VALUES (1, 'antigravity', 'gemini-3.8-flash-low', 'ok')"
            )
            con.commit()

        cfg = adv.AdvisorConfig()
        found = adv.discover_backends(cfg, probe_network=True, refresh=True)
        assert found and found[0].id == "9router"
        assert found[0].available is True
        assert found[0].has_api_key is True
        assert "agy-flash-3.8-high" in found[0].models
        assert "ag/gemini-3.8-flash-low" in found[0].models
        assert "cx/gpt-6-sol" in found[0].models
        assert found[0].selected_model == "ag/gemini-3.8-flash-low"
        # Ensure API key never leaks into as_dict or persisted config
        assert fake_r9_key not in json.dumps(found[0].as_dict())

        # Chat completions with <think> stripping
        res1 = adv.advise_artifacts([art], backend_override="9router")
        assert res1.backend_used == "9router"
        assert res1.model_used == "ag/gemini-3.8-flash-low"
        assert res1.verdicts[art.node_id].verdict == "safe_clean"
        assert f"Bearer {fake_r9_key}" in seen_auth

        # Responses API fallback when /chat/completions returns 404
        fail_chat_once["flag"] = True
        res2 = adv.advise_artifacts(
            [art], backend_override="9router", model_override="cx/gpt-6-sol"
        )
        assert res2.backend_used == "9router"
        assert res2.model_used == "cx/gpt-6-sol"
        assert res2.verdicts[art.node_id].verdict == "safe_clean"
        assert any(p.endswith("/responses") for p in seen_paths)
    finally:
        srv.shutdown()
        srv.server_close()


def test_flexible_custom_providers_and_per_backend_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Orca-style custom providers, per-backend model isolation, and RAM-only session API keys."""
    monkeypatch.setenv("ADC_DATA_DIR", str(tmp_path / "adc-data"))
    fake_home = tmp_path / "home"
    fake_appdata = tmp_path / "roaming"
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(adv.shutil, "which", lambda *_a, **_k: None)
    adv.clear_session_api_keys()
    adv.clear_backend_probe_cache()

    d = tmp_path / "brain_anth"
    _write(d / "log.txt", "finished output")
    art = _make_artifact(d, kind="generated_bloat", bloat_ratio=1.0, knowledge_ratio=0.0)

    seen_x_api_key: list[str] = []
    verdict_json = json.dumps(
        {
            "items": [
                {
                    "node_id": art.node_id,
                    "verdict": "safe_clean",
                    "confidence": 90,
                    "risk_level": "low",
                    "summary_vi": "Log Anthropic test.",
                    "summary_en": "Anthropic provider test.",
                    "prediction_vi": "An toàn.",
                    "prediction_en": "Safe.",
                    "action_vi": "Dọn.",
                    "action_en": "Clean.",
                }
            ]
        }
    )

    class _MockAnthropic(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            seen_x_api_key.append(self.headers.get("x-api-key", ""))
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            body = json.dumps(
                {"content": [{"type": "text", "text": verdict_json}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _MockAnthropic)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    try:
        cfg = adv.update_advisor_config(
            {
                "backend": "provider:my-anth",
                "backend_models": {
                    "provider:my-anth": "claude-sonnet-4-5",
                    "grok": "grok-4.7",
                },
                "providers": [
                    {
                        "id": "provider:my-anth",
                        "name": "My Anthropic Proxy",
                        "protocol": "anthropic",
                        "endpoint": f"http://127.0.0.1:{port}/v1",
                        "default_model": "claude-haiku-4-5",
                        "models": ["claude-haiku-4-5", "claude-sonnet-4-5"],
                    }
                ],
                "session_api_key_target": "provider:my-anth",
                "session_api_key": "sk-" + "ant-ram-only-12345",
            }
        )
        # Session key MUST NEVER be written to ai_advisor.json!
        saved_disk = adv.advisor_config_path().read_text(encoding="utf-8")
        fake_ant_key = "sk-" + "ant-ram-only-12345"
        assert fake_ant_key not in saved_disk
        assert cfg.model_for("provider:my-anth") == "claude-sonnet-4-5"
        assert cfg.model_for("grok") == "grok-4.7"
        assert cfg.model_for("agy") == ""

        found = adv.discover_backends(cfg, probe_network=True, refresh=True)
        prof_info = next(b for b in found if b.id == "provider:my-anth")
        assert prof_info.available is True
        assert prof_info.protocol == "anthropic"
        assert prof_info.has_api_key is True
        assert prof_info.selected_model == "claude-sonnet-4-5"

        res = adv.advise_artifacts([art], config=cfg)
        assert res.backend_used == "provider:my-anth"
        assert res.model_used == "claude-sonnet-4-5"
        assert res.verdicts[art.node_id].verdict == "safe_clean"
        assert seen_x_api_key == [fake_ant_key]
    finally:
        adv.clear_session_api_keys()
        srv.shutdown()
        srv.server_close()
