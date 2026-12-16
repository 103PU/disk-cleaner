r"""AI Model & Agent-Assisted Brain Analyzer / Decision Advisor.

Raw filesystem heuristics alone cannot answer the question users face when
looking at dozens of UUID AI brain folders, conversation transcripts, archives,
or agent git worktrees: *"What is actually inside this brain, what breaks if I
delete it, and is it genuinely safe to remove?"*

This module bridges that gap safely in four stages:

1. **Read-Only Evidence Extraction**: Samples directory layout, markdown
   headings, checklist completion (``[x]`` vs ``[ ]``), completion/WIP markers,
   bounded head+tail JSONL transcript intents, and ``git status --porcelain``
   for agent worktrees — without ever following reparse points or junctions.
2. **Secret Redaction**: Strips API keys, JWTs, Bearer tokens, PEM blocks, and
   credential assignments before any snippet leaves the local process.
3. **Dynamic Installed-Agent Discovery & Strict User-Selected Execution**:
   Dynamically discovers installed AI coding agent CLIs on the host (Antigravity
   ``agy``, Claude Code, OpenAI Codex, GitHub Copilot CLI, Kiro CLI, Qoder CLI,
   Grok CLI, Gemini CLI, OpenCode, Cursor Agent, Aider, Qwen Code, Goose, plus
   optional custom Agent CLI and configured Ollama / OpenAI-compatible endpoints)
   using stdlib only (preserving Layer-1 isolation) and invokes **strictly the
   installed agent the user selected** in read-only non-interactive mode with
   ``shell=False`` and ``CREATE_NO_WINDOW`` — never silently falling back to a
   fixed local heuristic script.
4. **Hard Safety Guardrails**: No LLM or external agent can EVER override
   ``is_active``, ``is_protected`` (Guard/exclusions), uncommitted dirty git
   worktrees, or unfinished human knowledge stores. Any unsafe model verdict is
   deterministically clamped with ``guard_clamped=True``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from .agent_analyzer import AgentArtifact, _open_sqlite_ro
from .audit import get as get_logger
from .fsutil import FILE_ATTRIBUTE_REPARSE_POINT, is_reparse
from .paths import ensure, local_dir, roaming_dir

_log = get_logger("ai_advisor")

CREATE_NO_WINDOW: Final = 0x08000000 if sys.platform == "win32" else 0
ADVISOR_CONFIG_FILENAME: Final = "ai_advisor.json"
DEFAULT_OLLAMA_URL: Final = "http://127.0.0.1:11434"
DEFAULT_OPENAI_COMPAT_URL: Final = "http://127.0.0.1:1234/v1"
DEFAULT_LMSTUDIO_URL: Final = "http://127.0.0.1:1234/v1"
DEFAULT_9ROUTER_URL: Final = "http://127.0.0.1:20128/v1"
DEFAULT_TIMEOUT_S: Final = 120.0
MIN_TIMEOUT_S: Final = 5.0
MAX_TIMEOUT_S: Final = 300.0
DEFAULT_MAX_BATCH: Final = 12
MIN_MAX_BATCH: Final = 1
MAX_MAX_BATCH: Final = 30
PROBE_CACHE_TTL_S: Final = 30.0
PROBE_HTTP_TIMEOUT_S: Final = 0.45
TCP_PROBE_TIMEOUT_S: Final = 0.18
NINE_ROUTER_MODELS_TIMEOUT_S: Final = 3.8
MAX_UI_MODELS: Final = 120
MAX_CUSTOM_PROVIDERS: Final = 24
PROVIDER_PROTOCOLS: Final[tuple[str, ...]] = (
    "openai_chat",
    "openai_responses",
    "anthropic",
    "ollama",
)
_PROVIDER_ID_RE: Final = re.compile(r"^provider:[a-z0-9][a-z0-9_-]{0,47}$")
_ENV_VAR_RE: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_CLI_CURATED_MODELS: Final[dict[str, tuple[str, ...]]] = {
    "agy": (
        "gemini-4-hydrogen-low",
        "gemini-3.8-flash-low",
        "gemini-3.8-flash-high",
        "gemini-4-argon-low",
        "gemini-4-carbon-low",
        "gemini-4-neon-low",
    ),
    "claude": (
        "claude-haiku-4-5",
        "claude-sonnet-4-5",
        "claude-sonnet-5",
        "claude-opus-5",
    ),
    "codex": (
        "gpt-6-sol",
        "gpt-5.4-mini",
        "o4-mini",
    ),
    "grok": (
        "grok-4.7",
        "grok-4-fast",
        "grok-3-mini",
    ),
    "gemini": (
        "gemini-2.5-flash",
        "gemini-2.5-pro",
    ),
    "copilot": (
        "gpt-4.1",
        "claude-sonnet-4.5",
        "gpt-5-mini",
    ),
    "qoder": (
        "efficient",
        "auto",
        "performance",
    ),
}
_NINE_ROUTER_PREFERRED_MODELS: Final[tuple[str, ...]] = (
    "ag/gemini-3.8-flash-low",
    "gemini/gemini-3.8-flash",
    "ag/gemini-4-hydrogen-low",
    "agy-flash-3.8-high",
    "free/deepseek-v4.1-flash",
    "gcli/grok-4.7",
    "ag/gemini-3.8-flash-high",
    "cx/gpt-6-sol",
)
_NINE_ROUTER_PROVIDER_PREFIX: Final[dict[str, str]] = {
    "antigravity": "ag",
    "codex": "cx",
    "gemini": "gemini",
    "gemini-cli": "gemini",
    "grok-cli": "gcli",
    "github": "gh",
    "qoder": "qd",
    "opencode": "oc",
    "mimo": "mmf",
}


@dataclass(frozen=True)
class AgentCliSpec:
    """Descriptor for dynamically discovering and invoking one installed Agent CLI."""

    id: str
    label_vi: str
    label_en: str
    exe_names: tuple[str, ...]
    known_rel_paths: tuple[tuple[str, str], ...] = ()
    default_model_label: str = ""


AGENT_SPECS: Final[tuple[AgentCliSpec, ...]] = (
    AgentCliSpec(
        id="agy",
        label_vi="Antigravity (AGY)",
        label_en="Antigravity (AGY)",
        exe_names=("agy.cmd", "agy", "agy.exe"),
        known_rel_paths=(
            ("APPDATA", r"npm\agy.cmd"),
            ("LOCALAPPDATA", r"agy\bin\agy.exe"),
            ("LOCALAPPDATA", r"Programs\Antigravity\bin\agy.exe"),
        ),
        default_model_label="agy-default",
    ),
    AgentCliSpec(
        id="claude",
        label_vi="Claude Code",
        label_en="Claude Code",
        exe_names=("claude.exe", "claude", "claude.cmd"),
        known_rel_paths=(
            ("USERPROFILE", r".local\bin\claude.exe"),
            ("APPDATA", r"npm\claude.cmd"),
        ),
        default_model_label="claude-default",
    ),
    AgentCliSpec(
        id="codex",
        label_vi="OpenAI Codex",
        label_en="OpenAI Codex",
        exe_names=("codex.cmd", "codex", "codex.exe"),
        known_rel_paths=(
            ("APPDATA", r"npm\codex.cmd"),
            ("USERPROFILE", r".local\bin\codex.exe"),
        ),
        default_model_label="codex-default",
    ),
    AgentCliSpec(
        id="copilot",
        label_vi="GitHub Copilot CLI",
        label_en="GitHub Copilot CLI",
        exe_names=("copilot.cmd", "copilot", "copilot.exe"),
        known_rel_paths=(
            ("APPDATA", r"npm\copilot.cmd"),
            ("USERPROFILE", r".copilot\bin\copilot.exe"),
        ),
        default_model_label="copilot-default",
    ),
    AgentCliSpec(
        id="kiro",
        label_vi="Kiro CLI",
        label_en="Kiro CLI",
        exe_names=("kiro-cli.exe", "kiro-cli", "kiro-cli.cmd", "kiro.exe"),
        known_rel_paths=(
            ("LOCALAPPDATA", r"Kiro-Cli\kiro-cli.exe"),
            ("LOCALAPPDATA", r"Programs\Kiro\bin\kiro-cli.exe"),
            ("APPDATA", r"npm\kiro-cli.cmd"),
        ),
        default_model_label="kiro-default",
    ),
    AgentCliSpec(
        id="qoder",
        label_vi="Qoder CLI",
        label_en="Qoder CLI",
        exe_names=("qodercli.exe", "qodercli", "qoder.cmd", "qoder"),
        known_rel_paths=(
            ("USERPROFILE", r".qoder\bin\qodercli\qodercli.exe"),
            ("USERPROFILE", r".qodersec\bin\qodercli.exe"),
            ("USERPROFILE", r".qoder\entry\qoder.cmd"),
        ),
        default_model_label="qoder-default",
    ),
    AgentCliSpec(
        id="grok",
        label_vi="Grok CLI",
        label_en="Grok CLI",
        exe_names=("grok.exe", "grok", "grok.cmd"),
        known_rel_paths=(
            ("USERPROFILE", r".grok\bin\grok.exe"),
            ("USERPROFILE", r".grok\bin\agent.exe"),
        ),
        default_model_label="grok-default",
    ),
    AgentCliSpec(
        id="gemini",
        label_vi="Gemini CLI",
        label_en="Gemini CLI",
        exe_names=("gemini.cmd", "gemini", "gemini.exe"),
        known_rel_paths=(("APPDATA", r"npm\gemini.cmd"),),
        default_model_label="gemini-default",
    ),
    AgentCliSpec(
        id="opencode",
        label_vi="OpenCode CLI",
        label_en="OpenCode CLI",
        exe_names=("opencode.exe", "opencode", "opencode.cmd"),
        known_rel_paths=(
            ("USERPROFILE", r".opencode\bin\opencode.exe"),
            ("APPDATA", r"npm\opencode.cmd"),
        ),
        default_model_label="opencode-default",
    ),
    AgentCliSpec(
        id="cursor_agent",
        label_vi="Cursor Agent CLI",
        label_en="Cursor Agent CLI",
        exe_names=("cursor-agent.exe", "cursor-agent", "cursor-agent.cmd"),
        known_rel_paths=(
            ("LOCALAPPDATA", r"Programs\cursor\resources\app\bin\cursor-agent.cmd"),
            ("USERPROFILE", r".local\bin\cursor-agent.exe"),
        ),
        default_model_label="cursor-default",
    ),
    AgentCliSpec(
        id="aider",
        label_vi="Aider CLI",
        label_en="Aider CLI",
        exe_names=("aider.exe", "aider", "aider.cmd"),
        known_rel_paths=(("USERPROFILE", r".local\bin\aider.exe"),),
        default_model_label="aider-default",
    ),
    AgentCliSpec(
        id="qwen",
        label_vi="Qwen Code CLI",
        label_en="Qwen Code CLI",
        exe_names=("qwen.cmd", "qwen", "qwen.exe"),
        known_rel_paths=(("APPDATA", r"npm\qwen.cmd"),),
        default_model_label="qwen-default",
    ),
    AgentCliSpec(
        id="goose",
        label_vi="Goose Agent CLI",
        label_en="Goose Agent CLI",
        exe_names=("goose.exe", "goose", "goose.cmd"),
        known_rel_paths=(("USERPROFILE", r".local\bin\goose.exe"),),
        default_model_label="goose-default",
    ),
)

_AGENT_SPEC_MAP: Final[dict[str, AgentCliSpec]] = {spec.id: spec for spec in AGENT_SPECS}
_LEGACY_BACKEND_ALIASES: Final[dict[str, str]] = {
    "claude_cli": "claude",
    "codex_cli": "codex",
    "gemini_cli": "gemini",
}
KNOWN_BACKEND_IDS: Final[tuple[str, ...]] = (
    "9router",
    *(spec.id for spec in AGENT_SPECS),
    "custom_cli",
    "ollama",
    "lmstudio",
    "openai_compat",
    "anthropic_compat",
)
_KNOWN_BACKEND_SET: Final[frozenset[str]] = frozenset(KNOWN_BACKEND_IDS)
_WINDOWS_EXEC_EXTS: Final[tuple[str, ...]] = (".exe", ".cmd", ".bat")

_MAX_SAMPLE_FILES: Final = 10
_MAX_DOC_HEADINGS: Final = 8
_MAX_SNIPPET_CHARS: Final = 1100
_MAX_READ_BYTES: Final = 16_384
_MAX_JSONL_HEAD_BYTES: Final = 393_216
_MAX_JSONL_TAIL_BYTES: Final = 49_152

_SKIP_SAMPLE_DIRS: Final[frozenset[str]] = frozenset(
    {"node_modules", ".git", ".hg", ".svn", "__pycache__", ".venv", "venv"}
)

_DOC_PRIORITY_NAMES: Final[tuple[str, ...]] = (
    "task.md",
    "walkthrough.md",
    "implementation_plan.md",
    "plan.md",
    "architecture.md",
    "system-state.md",
    "latest.md",
    "agents.md",
    "claude.md",
    "readme.md",
)

_DONE_RE: Final = re.compile(
    r"\b(?:complete|completed|finished|merged|done|resolved|shipped|verified|fixed|passed)\b",
    re.IGNORECASE,
)
_WIP_RE: Final = re.compile(
    r"\b(?:in[ _-]?progress|wip|todo|fixme|blocked|pending|draft|uncommitted|ongoing)\b",
    re.IGNORECASE,
)
_CHECK_DONE_RE: Final = re.compile(r"^\s*[-*]\s*\[[xX]\]", re.MULTILINE)
_CHECK_OPEN_RE: Final = re.compile(r"^\s*[-*]\s*\[ \]", re.MULTILINE)
_HEADING_RE: Final = re.compile(r"^\s{0,3}#{1,3}\s+(.+?)\s*$", re.MULTILINE)

# Redaction patterns applied BEFORE any text leaves the local process.
_SECRET_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+ PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(
            r"\b(?:sk|rk|pk)[_-](?:proj-|live[_-]|test[_-]|ant-)?[A-Za-z0-9_-]{16,}\b"
        ),
        "[REDACTED_KEY]",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}\b"),
        "[REDACTED_GH_TOKEN]",
    ),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"), "[REDACTED_HF_TOKEN]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_GL_TOKEN]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"), "[REDACTED_NPM_TOKEN]"),
    (re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"), "[REDACTED_GROQ_KEY]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer [REDACTED_TOKEN]"),
    (
        re.compile(
            r"""(?i)(["']?)([A-Za-z0-9_-]*(?:api[_-]?key|client[_-]?secret|private[_-]?key|"""
            r"""secret|password|passwd|access[_-]?token|refresh[_-]?token|auth[_-]?token|"""
            r"""token))\1\s*[:=]\s*(['"]?)([^\s'",;}{\\]{6,})\3"""
        ),
        r"\1\2\1: \3[REDACTED]\3",
    ),
)

_PROBE_LOCK = threading.Lock()
_PROBE_CACHE: dict[str, tuple[float, tuple[AdvisorBackendInfo, ...]]] = {}
_SESSION_KEYS_LOCK = threading.Lock()
_SESSION_API_KEYS: dict[str, str] = {}


def set_session_api_key(target_id: str, raw_key: str) -> None:
    """Store or clear a volatile in-memory API key (NEVER written to disk)."""
    key_id = _normalize_backend_id(target_id)
    if not key_id:
        return
    cleaned = raw_key.strip() if isinstance(raw_key, str) else ""
    with _SESSION_KEYS_LOCK:
        if cleaned:
            _SESSION_API_KEYS[key_id] = cleaned
        else:
            _SESSION_API_KEYS.pop(key_id, None)


def get_session_api_key(target_id: str) -> str:
    """Return the volatile in-memory API key for *target_id*, if set."""
    key_id = _normalize_backend_id(target_id)
    if not key_id:
        return ""
    with _SESSION_KEYS_LOCK:
        return _SESSION_API_KEYS.get(key_id, "")


def clear_session_api_keys() -> None:
    """Clear all in-memory session API keys (primarily for tests)."""
    with _SESSION_KEYS_LOCK:
        _SESSION_API_KEYS.clear()


def _user_home() -> Path:
    """Return user profile directory respecting ``USERPROFILE`` env overrides."""
    env_home = os.environ.get("USERPROFILE", "").strip()
    if env_home:
        return Path(env_home)
    return Path.home()


def _is_endpoint_tcp_reachable(url: str, timeout_s: float = 0.35) -> bool:
    """Fast loopback HTTP/TCP probe via stdlib ``urllib`` so closed local ports fail fast."""
    parsed = urllib.parse.urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host not in ("127.0.0.1", "localhost", "::1"):
        return True
    root_url = f"{parsed.scheme}://{parsed.netloc}/"
    req = urllib.request.Request(root_url, method="HEAD")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout_s):  # noqa: S310
            return True
    except urllib.error.HTTPError:
        # Any HTTP status (401/404/405/501) proves the local server is listening.
        return True
    except OSError:
        return False


class AdvisorCancelledError(Exception):
    """Raised internally when an in-flight AI Brain Advisor call is cancelled."""


class AdvisorBackendError(RuntimeError):
    """Raised when the user-selected AI Agent cannot execute or complete inspection."""

    def __init__(
        self,
        code: str,
        backend_id: str,
        label_vi: str,
        label_en: str,
        detail: str,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.backend_id = backend_id
        self.label_vi = label_vi
        self.label_en = label_en
        self.detail = detail


def _normalize_backend_id(raw: object) -> str:
    """Normalize a backend identifier, rejecting removed legacy local pseudo-backends."""
    if not isinstance(raw, str):
        return ""
    val = raw.strip().lower()
    if not val or val in ("auto", "heuristic_deep"):
        return ""
    val = _LEGACY_BACKEND_ALIASES.get(val, val)
    if val in _KNOWN_BACKEND_SET or _PROVIDER_ID_RE.match(val):
        return val
    return ""


def _clean_provider_id(raw: object, fallback_name: str = "") -> str:
    """Normalize a custom provider ID to ``provider:<slug>``."""
    base = str(raw).strip().lower() if isinstance(raw, str) and raw.strip() else ""
    if base.startswith("provider:"):
        base = base[len("provider:") :]
    if not base and fallback_name:
        base = fallback_name.strip().lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", base).strip("-_")[:48]
    if not slug or not slug[0].isalnum():
        return ""
    cand = f"provider:{slug}"
    return cand if _PROVIDER_ID_RE.match(cand) else ""


def _clean_env_var(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    return val if _ENV_VAR_RE.match(val) else ""


def _clean_models_tuple(raw: object, *, limit: int = 64) -> tuple[str, ...]:
    items: list[str] = []
    seen: set[str] = set()
    if isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[,\n;]+", raw)]
    elif isinstance(raw, list | tuple):
        parts = [str(p).strip() for p in raw if isinstance(p, str)]
    else:
        return ()
    for one in parts:
        cleaned = _clean_model(one)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
            if len(items) >= limit:
                break
    return tuple(items)


def _clean_custom_cli(raw: object) -> str:
    """Validate an optional user-supplied local Agent CLI executable path."""
    if not isinstance(raw, str):
        return ""
    val = raw.strip().strip('"').strip("'")
    if not val or len(val) > 512 or any(ord(ch) < 32 for ch in val):
        return ""
    try:
        path = Path(val)
        if not path.is_file():
            return ""
        if sys.platform == "win32":
            if path.suffix.lower() not in _WINDOWS_EXEC_EXTS:
                return ""
        elif not os.access(str(path), os.X_OK):
            return ""
        return str(path)
    except OSError:
        return ""


def _backend_labels(
    backend_id: str,
    custom_cli: str = "",
    providers: Sequence[AdvisorProviderProfile] = (),
) -> tuple[str, str]:
    if backend_id == "9router":
        return "9Router (Tự động phát hiện)", "9Router (Auto-detected)"
    if backend_id == "lmstudio":
        return "LM Studio (Cục bộ)", "LM Studio (Local)"
    if backend_id == "anthropic_compat":
        return "Anthropic-Compatible API", "Anthropic-Compatible API"
    for prof in providers:
        if prof.id == backend_id:
            return prof.name, prof.name
    spec = _AGENT_SPEC_MAP.get(backend_id)
    if spec is not None:
        return spec.label_vi, spec.label_en
    if backend_id == "ollama":
        return "Ollama (Model cục bộ)", "Ollama (Local LLM)"
    if backend_id == "openai_compat":
        return "OpenAI-Compatible API", "OpenAI-Compatible API"
    if backend_id == "custom_cli":
        base = os.path.basename(custom_cli) if custom_cli else "CLI"
        return f"Agent tuỳ chỉnh ({base})", f"Custom Agent ({base})"
    return backend_id, backend_id


def redact_secrets(text: str) -> tuple[str, int]:
    """Scrub likely API keys, tokens, JWTs, and passwords from *text*."""
    if not text:
        return "", 0
    out = text
    total_hits = 0
    for pattern, repl in _SECRET_PATTERNS:
        out, count = pattern.subn(repl, out)
        total_hits += count
    return out, total_hits


def _is_valid_http_url(url: str) -> bool:
    """Permit only ``http://`` or ``https://`` URLs (prevents ``file://`` SSRF)."""
    text = url.strip()
    if not text or len(text) > 512:
        return False
    parsed = urllib.parse.urlparse(text)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _clean_endpoint(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip().rstrip("/")
    if not val:
        return ""
    return val if _is_valid_http_url(val) else ""


def _clean_model(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    if len(val) > 128 or any(ord(ch) < 32 for ch in val):
        return ""
    return val


def _clamp_float(raw: object, fallback: float, *, low: float, high: float) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return fallback
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, val))


def _clamp_int(raw: object, fallback: int, *, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return fallback
    try:
        val = int(raw)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return max(low, min(high, val))


# ---------------------------------------------------------------------------
# Configuration (no secrets ever persisted to disk)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AdvisorProviderProfile:
    """User-defined flexible LLM provider profile (Orca-style, zero secrets on disk)."""

    id: str
    name: str
    protocol: str = "openai_chat"
    endpoint: str = ""
    api_key_env: str = ""
    default_model: str = ""
    models: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "protocol": self.protocol,
            "endpoint": self.endpoint,
            "api_key_env": self.api_key_env,
            "default_model": self.default_model,
            "models": list(self.models),
        }

    @classmethod
    def from_dict(cls, raw: object) -> AdvisorProviderProfile | None:
        if not isinstance(raw, Mapping):
            return None
        name = " ".join(str(raw.get("name", "")).split())[:64]
        pid = _clean_provider_id(raw.get("id", ""), fallback_name=name)
        endpoint = _clean_endpoint(raw.get("endpoint", ""))
        if not pid or not endpoint:
            return None
        if not name:
            name = pid[len("provider:") :]
        proto_raw = str(raw.get("protocol", "openai_chat")).strip().lower()
        protocol = proto_raw if proto_raw in PROVIDER_PROTOCOLS else "openai_chat"
        return cls(
            id=pid,
            name=name,
            protocol=protocol,
            endpoint=endpoint,
            api_key_env=_clean_env_var(raw.get("api_key_env", "")),
            default_model=_clean_model(raw.get("default_model", "")),
            models=_clean_models_tuple(raw.get("models", ())),
        )


def _clean_backend_models(raw: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, Mapping):
        return ()
    pairs: dict[str, str] = {}
    for k, v in raw.items():
        bid = _normalize_backend_id(k)
        mdl = _clean_model(v)
        if bid and mdl:
            pairs[bid] = mdl
    return tuple(sorted(pairs.items()))


def _clean_providers(raw: object) -> tuple[AdvisorProviderProfile, ...]:
    if not isinstance(raw, list | tuple):
        return ()
    out: list[AdvisorProviderProfile] = []
    seen: set[str] = set()
    for entry in raw:
        prof = AdvisorProviderProfile.from_dict(entry)
        if prof is not None and prof.id not in seen:
            seen.add(prof.id)
            out.append(prof)
            if len(out) >= MAX_CUSTOM_PROVIDERS:
                break
    return tuple(out)


@dataclass(frozen=True)
class AdvisorConfig:
    """Validated user configuration for the AI Brain Advisor."""

    backend: str = ""
    model: str = ""
    endpoint: str = ""
    custom_cli: str = ""
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_batch: int = DEFAULT_MAX_BATCH
    backend_models: tuple[tuple[str, str], ...] = ()
    providers: tuple[AdvisorProviderProfile, ...] = ()

    def model_for(self, backend_id: str) -> str:
        """Resolve the saved model override for *backend_id* without cross-backend leakage."""
        bid = _normalize_backend_id(backend_id)
        if bid:
            for k, v in self.backend_models:
                if k == bid and v:
                    return v
        if self.model and (not self.backend or self.backend == bid):
            return self.model
        return ""

    def provider_by_id(self, backend_id: str) -> AdvisorProviderProfile | None:
        bid = _normalize_backend_id(backend_id)
        for prof in self.providers:
            if prof.id == bid:
                return prof
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "model": self.model,
            "endpoint": self.endpoint,
            "custom_cli": self.custom_cli,
            "timeout_s": self.timeout_s,
            "max_batch": self.max_batch,
            "backend_models": dict(self.backend_models),
            "providers": [p.as_dict() for p in self.providers],
        }

    @classmethod
    def from_dict(cls, raw: object) -> AdvisorConfig:
        if not isinstance(raw, Mapping):
            return cls()
        return cls(
            backend=_normalize_backend_id(raw.get("backend", "")),
            model=_clean_model(raw.get("model", "")),
            endpoint=_clean_endpoint(raw.get("endpoint", "")),
            custom_cli=_clean_custom_cli(raw.get("custom_cli", "")),
            timeout_s=_clamp_float(
                raw.get("timeout_s"), DEFAULT_TIMEOUT_S, low=MIN_TIMEOUT_S, high=MAX_TIMEOUT_S
            ),
            max_batch=_clamp_int(
                raw.get("max_batch"), DEFAULT_MAX_BATCH, low=MIN_MAX_BATCH, high=MAX_MAX_BATCH
            ),
            backend_models=_clean_backend_models(raw.get("backend_models")),
            providers=_clean_providers(raw.get("providers")),
        )


def advisor_config_path() -> Path:
    return roaming_dir() / ADVISOR_CONFIG_FILENAME


def load_advisor_config() -> AdvisorConfig:
    try:
        with open(advisor_config_path(), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return AdvisorConfig()
    return AdvisorConfig.from_dict(raw)


def save_advisor_config(cfg: AdvisorConfig) -> bool:
    target = advisor_config_path()
    tmp = target.parent / f".{ADVISOR_CONFIG_FILENAME}.tmp"
    try:
        ensure(target.parent)
        tmp.write_text(
            json.dumps(cfg.as_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(target)
    except OSError:
        tmp.unlink(missing_ok=True)
        return False
    return True


def update_advisor_config(changes: Mapping[str, Any]) -> AdvisorConfig:
    current = load_advisor_config().as_dict()
    for key in (
        "backend",
        "model",
        "endpoint",
        "custom_cli",
        "timeout_s",
        "max_batch",
        "backend_models",
        "providers",
    ):
        if key in changes:
            current[key] = changes[key]
    if "session_api_key" in changes:
        target_id = str(
            changes.get("session_api_key_target")
            or changes.get("backend")
            or current.get("backend")
            or ""
        )
        raw_secret = changes.get("session_api_key")
        set_session_api_key(target_id, raw_secret if isinstance(raw_secret, str) else "")
    merged = AdvisorConfig.from_dict(current)
    save_advisor_config(merged)
    clear_backend_probe_cache()
    return merged


# ---------------------------------------------------------------------------
# Backend Discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AdvisorBackendInfo:
    """Availability and metadata for one detected AI reasoning backend."""

    id: str
    label_vi: str
    label_en: str
    kind: str  # "router_llm" | "local_llm" | "api_llm" | "agent_cli"
    available: bool
    models: tuple[str, ...] = ()
    selected_model: str = ""
    detail: str = ""
    executable: str = ""
    protocol: str = ""
    has_api_key: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label_vi": self.label_vi,
            "label_en": self.label_en,
            "kind": self.kind,
            "available": self.available,
            "models": list(self.models[:MAX_UI_MODELS]),
            "selected_model": self.selected_model,
            "detail": self.detail,
            "protocol": self.protocol,
            "has_api_key": self.has_api_key,
        }


def clear_backend_probe_cache() -> None:
    with _PROBE_LOCK:
        _PROBE_CACHE.clear()


def _close_http_connections(conns: list[Any], resps: list[Any]) -> None:
    """Forcibly close active HTTP connections and sockets to abort in-flight I/O."""
    for resp in list(resps):
        with contextlib.suppress(Exception):
            resp.close()
    for conn in list(conns):
        sock = getattr(conn, "sock", None)
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(2)  # SHUT_RDWR / Winsock SD_BOTH
            # HTTPResponse wraps sock via makefile('rb'), incrementing _io_refs so
            # sock.close() defers OS closesocket(); _real_close() aborts recv() now.
            real_close = getattr(sock, "_real_close", None)
            if callable(real_close):
                with contextlib.suppress(OSError):
                    real_close()
            with contextlib.suppress(OSError):
                sock.close()
        with contextlib.suppress(Exception):
            conn.close()


def _urlopen_json(
    req: urllib.request.Request,
    *,
    timeout_s: float,
    max_bytes: int,
    cancel_event: threading.Event | None = None,
) -> Any:
    """Execute *req* and parse JSON, closing the underlying TCP socket immediately on cancel."""
    if cancel_event is None:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            raw = resp.read(max_bytes)
        return json.loads(raw.decode("utf-8", errors="ignore"))

    if cancel_event.is_set():
        raise AdvisorCancelledError("AI advisor HTTP request cancelled")

    conn_lock = threading.Lock()
    conns: list[Any] = []
    resps: list[Any] = []
    result_box: list[Any] = []
    err_box: list[BaseException] = []
    done = threading.Event()

    def _wrap_conn_factory(http_class: Any) -> Any:
        def _make(host: str, **kw: Any) -> Any:
            conn = http_class(host, **kw)
            with conn_lock:
                conns.append(conn)
            return conn

        return _make

    class _TrackHTTPHandler(urllib.request.HTTPHandler):
        def do_open(
            self,
            http_class: Any,
            req: urllib.request.Request,
            **http_conn_args: Any,
        ) -> Any:
            return super().do_open(_wrap_conn_factory(http_class), req, **http_conn_args)

    class _TrackHTTPSHandler(urllib.request.HTTPSHandler):
        def do_open(
            self,
            http_class: Any,
            req: urllib.request.Request,
            **http_conn_args: Any,
        ) -> Any:
            return super().do_open(_wrap_conn_factory(http_class), req, **http_conn_args)

    opener = urllib.request.build_opener(_TrackHTTPHandler(), _TrackHTTPSHandler())

    def _do_request() -> None:
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                with conn_lock:
                    resps.append(resp)
                raw = resp.read(max_bytes)
            result_box.append(json.loads(raw.decode("utf-8", errors="ignore")))
        except BaseException as exc:
            err_box.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=_do_request, daemon=True, name="adc-ai-http")
    worker.start()
    while not done.wait(timeout=0.05):
        if cancel_event.is_set():
            with conn_lock:
                _close_http_connections(conns, resps)
            if not done.wait(timeout=0.15):
                with conn_lock:
                    _close_http_connections(conns, resps)
                done.wait(timeout=0.15)
            raise AdvisorCancelledError("AI advisor HTTP request cancelled")
    if cancel_event.is_set():
        raise AdvisorCancelledError("AI advisor HTTP request cancelled")
    if err_box:
        raise err_box[0]
    return result_box[0]


def _http_get_json(
    url: str,
    *,
    timeout_s: float,
    headers: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
) -> Any:
    if not _is_valid_http_url(url):
        raise ValueError(f"invalid URL scheme: {url}")
    req_headers = {"Accept": "application/json", "User-Agent": "DiskCleanUp-Advisor/2.7"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")  # noqa: S310
    return _urlopen_json(req, timeout_s=timeout_s, max_bytes=524_288, cancel_event=cancel_event)


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_s: float,
    headers: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
) -> Any:
    if not _is_valid_http_url(url):
        raise ValueError(f"invalid URL scheme: {url}")
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorCancelledError("AI advisor HTTP request cancelled")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "DiskCleanUp-Advisor/2.7",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(  # noqa: S310
        url, data=body, headers=req_headers, method="POST"
    )
    return _urlopen_json(req, timeout_s=timeout_s, max_bytes=524_288, cancel_event=cancel_event)


def _probe_ollama(
    endpoint: str,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
    *,
    preferred_model: str = "",
) -> AdvisorBackendInfo:
    base = endpoint.rstrip("/") if endpoint else DEFAULT_OLLAMA_URL
    if not _is_endpoint_tcp_reachable(base):
        return AdvisorBackendInfo(
            id="ollama",
            label_vi="Ollama (Model cục bộ)",
            label_en="Ollama (Local LLM)",
            kind="local_llm",
            available=False,
            detail="offline",
            protocol="ollama",
        )
    try:
        get_kw: dict[str, Any] = {"timeout_s": timeout_s}
        if cancel_event is not None:
            get_kw["cancel_event"] = cancel_event
        data = _http_get_json(f"{base}/api/tags", **get_kw)
        models_raw = data.get("models", []) if isinstance(data, dict) else []
        models = tuple(
            str(m.get("name", "")).strip()
            for m in models_raw
            if isinstance(m, dict) and str(m.get("name", "")).strip()
        )
        if models:
            sel = preferred_model if preferred_model in models else models[0]
            return AdvisorBackendInfo(
                id="ollama",
                label_vi="Ollama (Model cục bộ)",
                label_en="Ollama (Local LLM)",
                kind="local_llm",
                available=True,
                models=models,
                selected_model=sel,
                detail=f"{base} ({len(models)} model)",
                protocol="ollama",
            )
        return AdvisorBackendInfo(
            id="ollama",
            label_vi="Ollama (Model cục bộ)",
            label_en="Ollama (Local LLM)",
            kind="local_llm",
            available=False,
            detail=f"{base} (no models pulled)",
            protocol="ollama",
        )
    except AdvisorCancelledError:
        raise
    except Exception:
        return AdvisorBackendInfo(
            id="ollama",
            label_vi="Ollama (Model cục bộ)",
            label_en="Ollama (Local LLM)",
            kind="local_llm",
            available=False,
            detail="offline",
            protocol="ollama",
        )


def _api_key_for_openai(backend_id: str = "openai_compat") -> str:
    return (
        get_session_api_key(backend_id)
        or os.environ.get("ADC_AI_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
    )


def _api_key_for_anthropic(backend_id: str = "anthropic_compat") -> str:
    return (
        get_session_api_key(backend_id)
        or os.environ.get("ADC_AI_API_KEY", "").strip()
        or os.environ.get("ANTHROPIC_API_KEY", "").strip()
        or os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip()
    )


def _probe_openai_compat(
    endpoint: str,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
    *,
    backend_id: str = "openai_compat",
    label_vi: str = "OpenAI-Compatible API",
    label_en: str = "OpenAI-Compatible API",
    kind: str = "api_llm",
    protocol: str = "openai_chat",
    api_key: str = "",
    pinned_models: tuple[str, ...] = (),
    preferred_model: str = "",
) -> AdvisorBackendInfo:
    base = endpoint.rstrip("/") if endpoint else DEFAULT_OPENAI_COMPAT_URL
    token = api_key.strip() or _api_key_for_openai(backend_id)
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    models_url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
    if _is_endpoint_tcp_reachable(base):
        try:
            get_kw: dict[str, Any] = {"timeout_s": timeout_s, "headers": headers}
            if cancel_event is not None:
                get_kw["cancel_event"] = cancel_event
            data = _http_get_json(models_url, **get_kw)
            rows = data.get("data", []) if isinstance(data, dict) else []
            live_models = [
                str(m.get("id", "")).strip()
                for m in rows
                if isinstance(m, dict) and str(m.get("id", "")).strip()
            ]
            merged = _merge_unique_models(pinned_models, live_models)
            sel = (
                preferred_model
                if preferred_model
                else (merged[0] if merged else "")
            )
            return AdvisorBackendInfo(
                id=backend_id,
                label_vi=label_vi,
                label_en=label_en,
                kind=kind,
                available=bool(merged),
                models=merged,
                selected_model=sel,
                detail=f"{base} ({len(merged)} model)" if merged else f"{base} (no models)",
                protocol=protocol,
                has_api_key=bool(token),
            )
        except AdvisorCancelledError:
            raise
        except Exception as exc:
            _log.debug("openai-compat probe failed for %s: %s", backend_id, exc)
    if endpoint and (token or pinned_models):
        sel = preferred_model or (pinned_models[0] if pinned_models else "")
        return AdvisorBackendInfo(
            id=backend_id,
            label_vi=label_vi,
            label_en=label_en,
            kind=kind,
            available=True,
            models=pinned_models,
            selected_model=sel,
            detail=f"{base} (configured)",
            protocol=protocol,
            has_api_key=bool(token),
        )
    return AdvisorBackendInfo(
        id=backend_id,
        label_vi=label_vi,
        label_en=label_en,
        kind=kind,
        available=False,
        models=pinned_models,
        selected_model=preferred_model,
        detail="offline",
        protocol=protocol,
        has_api_key=bool(token),
    )


def _merge_unique_models(*groups: Sequence[str], limit: int = MAX_UI_MODELS) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            m = _clean_model(item)
            if m and m not in seen:
                seen.add(m)
                out.append(m)
                if len(out) >= limit:
                    return tuple(out)
    return tuple(out)


def _locate_9router_dirs() -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    candidates: list[Path] = []
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        candidates.append(Path(appdata) / "9router")
    candidates.append(_user_home() / ".9router")
    for cand in candidates:
        norm = os.path.normcase(os.path.normpath(str(cand)))
        if norm not in seen and cand.is_dir():
            seen.add(norm)
            out.append(cand)
    return out


def _read_codex_9router_url() -> str:
    toml_path = _user_home() / ".codex" / "config.toml"
    if not toml_path.is_file():
        return ""
    try:
        lines = toml_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return ""
    in_section = False
    for raw in lines:
        line = raw.strip()
        if line.startswith("["):
            in_section = line.lower() == "[model_providers.9router]"
            continue
        if in_section and line.lower().startswith("base_url"):
            m = re.search(r'=\s*["\']([^"\']+)["\']', line)
            if m:
                cleaned = _clean_endpoint(m.group(1))
                if cleaned:
                    return cleaned
    return ""


def _read_claude_settings_env() -> dict[str, Any]:
    path = _user_home() / ".claude" / "settings.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _has_9router_presence(cfg: AdvisorConfig) -> bool:
    if cfg.backend == "9router":
        return True
    if _locate_9router_dirs():
        return True
    return bool(_read_codex_9router_url())


def _resolve_9router_endpoint(cfg: AdvisorConfig) -> str:
    if cfg.backend == "9router" and cfg.endpoint:
        return cfg.endpoint
    for rdir in _locate_9router_dirs():
        pid_file = rdir / "launcher.pid"
        if pid_file.is_file():
            with contextlib.suppress(OSError, ValueError, TypeError):
                raw = json.loads(pid_file.read_text(encoding="utf-8", errors="ignore"))
                port = int(raw.get("port", 0)) if isinstance(raw, dict) else 0
                if 1 <= port <= 65535:
                    return f"http://127.0.0.1:{port}/v1"
    codex_url = _read_codex_9router_url()
    if codex_url:
        return codex_url
    claude = _read_claude_settings_env()
    raw_env = claude.get("env")
    env_map: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
    anth_url = _clean_endpoint(env_map.get("ANTHROPIC_BASE_URL", ""))
    if anth_url and ("127.0.0.1" in anth_url or "localhost" in anth_url):
        return anth_url
    return DEFAULT_9ROUTER_URL


def _resolve_9router_token(base_url: str) -> str:
    """Resolve local 9Router API key strictly in memory (never written to disk)."""
    sess = get_session_api_key("9router")
    if sess:
        return sess
    env_tok = os.environ.get("ADC_9ROUTER_API_KEY", "").strip()
    if env_tok:
        return env_tok
    for rdir in _locate_9router_dirs():
        db_path = rdir / "db" / "data.sqlite"
        if db_path.is_file():
            try:
                with _open_sqlite_ro(str(db_path), timeout=0.6) as con:
                    row = con.execute(
                        "SELECT key FROM apiKeys WHERE isActive=1 ORDER BY createdAt ASC LIMIT 1"
                    ).fetchone()
                    if row and row[0]:
                        return str(row[0]).strip()
            except Exception:  # noqa: S110
                pass
    claude = _read_claude_settings_env()
    raw_env = claude.get("env")
    env_map: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
    anth_url = _clean_endpoint(env_map.get("ANTHROPIC_BASE_URL", ""))
    anth_netloc = urllib.parse.urlparse(anth_url).netloc if anth_url else ""
    if anth_netloc and anth_netloc == urllib.parse.urlparse(base_url).netloc:
        tok = str(env_map.get("ANTHROPIC_AUTH_TOKEN", "")).strip()
        if tok:
            return tok
    return ""


def _collect_9router_sqlite_models() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(recent_ok_models, combo_models)`` ordered most-recently-healthy first."""
    combos: list[str] = []
    recent: list[str] = []
    for rdir in _locate_9router_dirs():
        db_path = rdir / "db" / "data.sqlite"
        if not db_path.is_file():
            continue
        try:
            with _open_sqlite_ro(str(db_path), timeout=0.6) as con:
                node_prefix: dict[str, str] = {}
                with contextlib.suppress(Exception):
                    for nid, raw_data in con.execute("SELECT id, data FROM providerNodes"):
                        if not raw_data:
                            continue
                        with contextlib.suppress(ValueError, TypeError):
                            nd = json.loads(raw_data)
                            pfx = str(nd.get("prefix", "")).strip() if isinstance(nd, dict) else ""
                            if pfx and nid:
                                node_prefix[str(nid)] = pfx
                with contextlib.suppress(Exception):
                    for (cname,) in con.execute("SELECT name FROM combos ORDER BY id ASC LIMIT 24"):
                        if cname and str(cname).strip():
                            combos.append(str(cname).strip())
                with contextlib.suppress(Exception):
                    rows = con.execute(
                        "SELECT provider, model FROM usageHistory "
                        "WHERE status IN ('ok', '200', 200) ORDER BY id DESC LIMIT 80"
                    ).fetchall()
                    for prov, mdl in rows:
                        m_str = str(mdl or "").strip()
                        p_str = str(prov or "").strip()
                        if not m_str:
                            continue
                        if "/" in m_str:
                            recent.append(m_str)
                        else:
                            pfx = node_prefix.get(p_str) or _NINE_ROUTER_PROVIDER_PREFIX.get(
                                p_str, ""
                            )
                            recent.append(f"{pfx}/{m_str}" if pfx else m_str)
        except Exception:  # noqa: S110
            pass
    return _merge_unique_models(recent), _merge_unique_models(combos)


def _pick_default_9router_model(
    models: Sequence[str],
    *,
    recent_ok: Sequence[str] = (),
    live_models: Sequence[str] = (),
    saved: str = "",
) -> str:
    if saved:
        return saved
    live_set = set(live_models)
    for m in recent_ok:
        if not live_set or m in live_set:
            return m
    mset = set(models)
    for pref in _NINE_ROUTER_PREFERRED_MODELS:
        if pref in mset:
            return pref
    return models[0] if models else ""


def _probe_9router(
    cfg: AdvisorConfig,
    timeout_s: float,
    *,
    probe_network: bool = True,
    refresh: bool = False,
    cancel_event: threading.Event | None = None,
) -> AdvisorBackendInfo:
    base = _resolve_9router_endpoint(cfg)
    token = _resolve_9router_token(base)
    saved_model = cfg.model_for("9router")
    recent_ok, combos = _collect_9router_sqlite_models()
    port_open = _is_endpoint_tcp_reachable(base) if probe_network else False

    live_models: list[str] = []
    if port_open and (refresh or (len(recent_ok) + len(combos)) < 5 or probe_network):
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        models_url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        req_timeout = max(timeout_s, NINE_ROUTER_MODELS_TIMEOUT_S)
        try:
            get_kw: dict[str, Any] = {"timeout_s": req_timeout, "headers": headers}
            if cancel_event is not None:
                get_kw["cancel_event"] = cancel_event
            data = _http_get_json(models_url, **get_kw)
            rows = data.get("data", []) if isinstance(data, dict) else []
            live_models = [
                str(m.get("id", "")).strip()
                for m in rows
                if isinstance(m, dict) and str(m.get("id", "")).strip()
            ]
        except AdvisorCancelledError:
            raise
        except Exception:
            live_models = []

    merged = _merge_unique_models(
        (saved_model,) if saved_model else (),
        recent_ok,
        combos,
        live_models,
    )
    selected = _pick_default_9router_model(
        merged, recent_ok=recent_ok, live_models=live_models, saved=saved_model
    )
    available = bool(port_open)
    parsed = urllib.parse.urlparse(base)
    host_port = parsed.netloc or base
    detail = (
        f"{host_port} ({len(merged)} model)"
        if available and merged
        else (f"{host_port} (online)" if available else f"{host_port} (offline)")
    )
    return AdvisorBackendInfo(
        id="9router",
        label_vi="9Router (Tự động phát hiện)",
        label_en="9Router (Auto-detected)",
        kind="router_llm",
        available=available,
        models=merged,
        selected_model=selected,
        detail=detail,
        protocol="openai_chat",
        has_api_key=bool(token),
    )


def _discover_cli_models(backend_id: str, saved_model: str = "") -> tuple[tuple[str, ...], str]:
    """Read non-secret configured models + curated model suggestions for an Agent CLI."""
    discovered: list[str] = []
    if saved_model:
        discovered.append(saved_model)
    home = _user_home()
    if backend_id == "agy":
        s_path = home / ".gemini" / "antigravity-cli" / "settings.json"
        if s_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                sd = json.loads(s_path.read_text(encoding="utf-8", errors="ignore"))
                mdl = str(sd.get("model", "")).strip() if isinstance(sd, dict) else ""
                if mdl and "orchestrator" not in mdl.lower():
                    discovered.append(mdl)
    elif backend_id == "claude":
        cd = _read_claude_settings_env()
        mdl = str(cd.get("model", "")).strip()
        if mdl:
            discovered.append(mdl)
        raw_env = cd.get("env")
        env_d: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
        for k in (
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
        ):
            val = str(env_d.get(k, "")).strip()
            if val:
                discovered.append(val)
    elif backend_id == "codex":
        toml_path = home / ".codex" / "config.toml"
        if toml_path.is_file():
            with contextlib.suppress(OSError):
                for raw in toml_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = raw.strip()
                    if line.startswith(("model ", "model=", "default_subagent_model")):
                        m = re.search(r'=\s*["\']([^"\']+)["\']', line)
                        if m:
                            discovered.append(m.group(1).strip())
    curated = _CLI_CURATED_MODELS.get(backend_id, ())
    merged = _merge_unique_models(discovered, curated)
    selected = saved_model or (merged[0] if merged else "")
    return merged, selected


def _resolve_profile_token(prof: AdvisorProviderProfile) -> str:
    sess = get_session_api_key(prof.id)
    if sess:
        return sess
    if prof.api_key_env:
        val = os.environ.get(prof.api_key_env, "").strip()
        if val:
            return val
    if prof.protocol == "anthropic":
        return _api_key_for_anthropic(prof.id)
    if prof.protocol in ("openai_chat", "openai_responses"):
        return _api_key_for_openai(prof.id)
    return ""


def _probe_custom_provider(
    prof: AdvisorProviderProfile,
    timeout_s: float,
    *,
    probe_network: bool = True,
    preferred_model: str = "",
    cancel_event: threading.Event | None = None,
) -> AdvisorBackendInfo:
    saved_pref = preferred_model or prof.default_model
    token = _resolve_profile_token(prof)
    if prof.protocol == "ollama":
        if probe_network and _is_endpoint_tcp_reachable(prof.endpoint):
            try:
                get_kw: dict[str, Any] = {"timeout_s": timeout_s}
                if cancel_event is not None:
                    get_kw["cancel_event"] = cancel_event
                data = _http_get_json(f"{prof.endpoint}/api/tags", **get_kw)
                rows = data.get("models", []) if isinstance(data, dict) else []
                live = [
                    str(m.get("name", "")).strip()
                    for m in rows
                    if isinstance(m, dict) and str(m.get("name", "")).strip()
                ]
                merged = _merge_unique_models(
                    (saved_pref,) if saved_pref else (), prof.models, live
                )
                return AdvisorBackendInfo(
                    id=prof.id,
                    label_vi=prof.name,
                    label_en=prof.name,
                    kind="local_llm",
                    available=bool(merged),
                    models=merged,
                    selected_model=saved_pref or (merged[0] if merged else ""),
                    detail=f"{prof.endpoint} ({len(merged)} model)",
                    protocol="ollama",
                    has_api_key=bool(token),
                )
            except AdvisorCancelledError:
                raise
            except Exception as exc:
                _log.debug("custom ollama provider probe failed for %s: %s", prof.id, exc)
        merged = _merge_unique_models((saved_pref,) if saved_pref else (), prof.models)
        return AdvisorBackendInfo(
            id=prof.id,
            label_vi=prof.name,
            label_en=prof.name,
            kind="local_llm",
            available=bool(merged),
            models=merged,
            selected_model=saved_pref or (merged[0] if merged else ""),
            detail=f"{prof.endpoint} (configured)" if merged else "offline",
            protocol="ollama",
            has_api_key=bool(token),
        )

    if prof.protocol == "anthropic":
        merged = _merge_unique_models(
            (saved_pref,) if saved_pref else (),
            prof.models,
            ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-5"),
        )
        reachable = bool(token) or (
            probe_network and _is_endpoint_tcp_reachable(prof.endpoint)
        )
        return AdvisorBackendInfo(
            id=prof.id,
            label_vi=prof.name,
            label_en=prof.name,
            kind="api_llm",
            available=reachable,
            models=merged,
            selected_model=saved_pref or (merged[0] if merged else ""),
            detail=f"{prof.endpoint} (anthropic)",
            protocol="anthropic",
            has_api_key=bool(token),
        )

    if not probe_network:
        merged = _merge_unique_models((saved_pref,) if saved_pref else (), prof.models)
        return AdvisorBackendInfo(
            id=prof.id,
            label_vi=prof.name,
            label_en=prof.name,
            kind="api_llm",
            available=bool(token or merged),
            models=merged,
            selected_model=saved_pref or (merged[0] if merged else ""),
            detail=f"{prof.endpoint} (configured)",
            protocol=prof.protocol,
            has_api_key=bool(token),
        )

    return _probe_openai_compat(
        prof.endpoint,
        timeout_s,
        cancel_event,
        backend_id=prof.id,
        label_vi=prof.name,
        label_en=prof.name,
        kind="api_llm",
        protocol=prof.protocol,
        api_key=token,
        pinned_models=_merge_unique_models(
            (saved_pref,) if saved_pref else (), prof.models
        ),
        preferred_model=saved_pref,
    )


_EXTRA_SEARCH_DIRS: Final[tuple[tuple[str, str], ...]] = (
    ("APPDATA", "npm"),
    ("USERPROFILE", r".local\bin"),
    ("LOCALAPPDATA", r"agy\bin"),
    ("LOCALAPPDATA", r"Programs\Antigravity\bin"),
    ("LOCALAPPDATA", r"Programs\Antigravity"),
    ("LOCALAPPDATA", "Kiro-Cli"),
    ("LOCALAPPDATA", r"Programs\Kiro\bin"),
    ("USERPROFILE", r".qoder\bin\qodercli"),
    ("USERPROFILE", r".qodersec\bin"),
    ("USERPROFILE", r".qoder\entry"),
    ("USERPROFILE", r".grok\bin"),
    ("USERPROFILE", r".opencode\bin"),
    ("USERPROFILE", r".bun\bin"),
    ("USERPROFILE", r".cargo\bin"),
    ("LOCALAPPDATA", r"Programs\Ollama"),
    ("LOCALAPPDATA", r"Microsoft\WinGet\Links"),
)


def _augmented_search_path() -> str:
    """Return ``PATH`` augmented with common user/Windows AI Agent CLI install folders."""
    raw = os.environ.get("PATH", "")
    parts = [p for p in raw.split(os.pathsep) if p]
    seen = {os.path.normcase(os.path.normpath(p)) for p in parts}
    for env_key, rel in _EXTRA_SEARCH_DIRS:
        base = os.environ.get(env_key, "").strip()
        if not base:
            continue
        cand = os.path.join(base, rel)
        norm = os.path.normcase(os.path.normpath(cand))
        if norm not in seen and os.path.isdir(cand):
            parts.append(cand)
            seen.add(norm)
    return os.pathsep.join(parts)


def _locate_agent_binary(spec: AgentCliSpec, search_path: str) -> str | None:
    """Locate an installed Agent CLI binary without spawning any subprocesses."""
    for env_key, rel in spec.known_rel_paths:
        base = os.environ.get(env_key, "").strip()
        if not base:
            continue
        cand = Path(base) / rel
        if cand.is_file():
            return str(cand)
    for name in spec.exe_names:
        found = shutil.which(name, path=search_path)
        if found and Path(found).is_file():
            return found
    return None


def _locate_ollama_binary(search_path: str) -> str | None:
    base = os.environ.get("LOCALAPPDATA", "").strip()
    if base:
        cand = Path(base) / "Programs" / "Ollama" / "ollama.exe"
        if cand.is_file():
            return str(cand)
    found = shutil.which("ollama", path=search_path)
    return found if found and Path(found).is_file() else None


def _route_endpoints(cfg: AdvisorConfig) -> tuple[str, str]:
    """Resolve ``(ollama_endpoint, openai_compat_endpoint)`` from *cfg.endpoint*."""
    ep = cfg.endpoint
    if not ep:
        return "", ""
    if cfg.backend == "ollama":
        return ep, ""
    if cfg.backend == "openai_compat":
        return "", ep
    low = ep.lower()
    if ("11434" in low or "ollama" in low) and not low.endswith("/v1"):
        return ep, ""
    return "", ep


def resolve_selected_backend(
    config: AdvisorConfig,
    backends: Sequence[AdvisorBackendInfo],
) -> str:
    """Pick the active backend ID: user's saved installed choice, else first installed agent."""
    available = [b for b in backends if b.available]
    if config.backend:
        for b in available:
            if b.id == config.backend:
                return b.id
    return available[0].id if available else ""


def discover_backends(
    config: AdvisorConfig | None = None,
    *,
    probe_network: bool = True,
    refresh: bool = False,
    include_unavailable: bool = False,
    cancel_event: threading.Event | None = None,
) -> tuple[AdvisorBackendInfo, ...]:
    """Dynamically detect 9Router, installed Agent CLIs, local LLMs, and custom providers."""
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorCancelledError("Backend discovery cancelled")
    cfg = config or load_advisor_config()
    ollama_ep, openai_ep = _route_endpoints(cfg)
    custom_exe = _clean_custom_cli(cfg.custom_cli)
    search_path = _augmented_search_path()
    ollama_bin = _locate_ollama_binary(search_path)
    has_9router = _has_9router_presence(cfg)
    with _SESSION_KEYS_LOCK:
        sess_keys_sig = ",".join(sorted(_SESSION_API_KEYS.keys()))
    prov_sig = ",".join(
        f"{p.id}:{p.protocol}:{p.endpoint}:{p.default_model}:{len(p.models)}"
        for p in cfg.providers
    )
    bm_sig = ",".join(f"{k}={v}" for k, v in cfg.backend_models)
    cache_key = (
        f"{cfg.backend}|{cfg.model}|{bm_sig}|{ollama_ep}|{openai_ep}|{custom_exe}|"
        f"{prov_sig}|{int(has_9router)}|{int(probe_network)}|"
        f"{int(include_unavailable)}|{bool(_api_key_for_openai())}|{sess_keys_sig}"
    )
    now = time.monotonic()

    if not refresh:
        with _PROBE_LOCK:
            cached = _PROBE_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < PROBE_CACHE_TTL_S:
                return cached[1]

    discovered: list[AdvisorBackendInfo] = []
    for spec in AGENT_SPECS:
        exe = _locate_agent_binary(spec, search_path)
        cli_models, cli_sel = (
            _discover_cli_models(spec.id, cfg.model_for(spec.id))
            if exe is not None
            else ((), "")
        )
        discovered.append(
            AdvisorBackendInfo(
                id=spec.id,
                label_vi=spec.label_vi,
                label_en=spec.label_en,
                kind="agent_cli",
                available=exe is not None,
                models=cli_models,
                selected_model=cli_sel,
                detail=os.path.basename(exe) if exe else "not installed",
                executable=exe or "",
            )
        )

    if custom_exe:
        lbl_vi, lbl_en = _backend_labels("custom_cli", custom_exe)
        c_mdl = cfg.model_for("custom_cli")
        discovered.append(
            AdvisorBackendInfo(
                id="custom_cli",
                label_vi=lbl_vi,
                label_en=lbl_en,
                kind="agent_cli",
                available=True,
                models=(c_mdl,) if c_mdl else (),
                selected_model=c_mdl,
                detail=os.path.basename(custom_exe),
                executable=custom_exe,
            )
        )

    should_probe_9router = has_9router
    should_probe_ollama = bool(ollama_bin or ollama_ep or cfg.backend == "ollama")
    should_probe_openai = bool(openai_ep or cfg.backend == "openai_compat")
    should_probe_anth = bool(cfg.backend == "anthropic_compat")
    should_probe_lms = bool(
        probe_network
        and (
            cfg.backend == "lmstudio"
            or _is_endpoint_tcp_reachable(DEFAULT_LMSTUDIO_URL, timeout_s=0.12)
        )
    )

    router_info: AdvisorBackendInfo | None = None
    ollama_info: AdvisorBackendInfo | None = None
    lmstudio_info: AdvisorBackendInfo | None = None
    openai_info: AdvisorBackendInfo | None = None
    anth_info: AdvisorBackendInfo | None = None
    custom_prov_infos: list[AdvisorBackendInfo] = []

    if probe_network and (
        should_probe_9router
        or should_probe_ollama
        or should_probe_openai
        or should_probe_lms
        or cfg.providers
    ):
        max_w = min(
            6,
            1
            + int(should_probe_9router)
            + int(should_probe_ollama)
            + int(should_probe_openai)
            + int(should_probe_lms)
            + len(cfg.providers),
        )
        with ThreadPoolExecutor(max_workers=max(1, max_w), thread_name_prefix="adc-ai-prb") as ex:
            f_9r = (
                ex.submit(
                    _probe_9router,
                    cfg,
                    PROBE_HTTP_TIMEOUT_S,
                    probe_network=True,
                    refresh=refresh,
                    cancel_event=cancel_event,
                )
                if should_probe_9router
                else None
            )
            f_ol = (
                ex.submit(
                    _probe_ollama,
                    ollama_ep,
                    PROBE_HTTP_TIMEOUT_S,
                    cancel_event,
                    preferred_model=cfg.model_for("ollama"),
                )
                if should_probe_ollama
                else None
            )
            f_lms = (
                ex.submit(
                    _probe_openai_compat,
                    DEFAULT_LMSTUDIO_URL,
                    PROBE_HTTP_TIMEOUT_S,
                    cancel_event,
                    backend_id="lmstudio",
                    label_vi="LM Studio (Cục bộ)",
                    label_en="LM Studio (Local)",
                    kind="local_llm",
                    protocol="openai_chat",
                    preferred_model=cfg.model_for("lmstudio"),
                )
                if should_probe_lms
                else None
            )
            f_oa = (
                ex.submit(
                    _probe_openai_compat,
                    openai_ep,
                    PROBE_HTTP_TIMEOUT_S,
                    cancel_event,
                    preferred_model=cfg.model_for("openai_compat"),
                )
                if should_probe_openai
                else None
            )
            f_provs = [
                ex.submit(
                    _probe_custom_provider,
                    prof,
                    PROBE_HTTP_TIMEOUT_S,
                    probe_network=True,
                    preferred_model=cfg.model_for(prof.id),
                    cancel_event=cancel_event,
                )
                for prof in cfg.providers
            ]
            if f_9r is not None:
                router_info = f_9r.result()
            if f_ol is not None:
                ollama_info = f_ol.result()
            if f_lms is not None:
                lmstudio_info = f_lms.result()
            if f_oa is not None:
                openai_info = f_oa.result()
            for fp in f_provs:
                custom_prov_infos.append(fp.result())
    else:
        if should_probe_9router:
            router_info = _probe_9router(
                cfg, PROBE_HTTP_TIMEOUT_S, probe_network=False, refresh=refresh
            )
        if should_probe_ollama:
            ollama_info = AdvisorBackendInfo(
                id="ollama",
                label_vi="Ollama (Model cục bộ)",
                label_en="Ollama (Local LLM)",
                kind="local_llm",
                available=bool(ollama_ep or ollama_bin),
                selected_model=cfg.model_for("ollama"),
                detail=os.path.basename(ollama_bin) if ollama_bin else (ollama_ep or "not probed"),
                executable=ollama_bin or "",
                protocol="ollama",
            )
        if should_probe_openai:
            openai_info = AdvisorBackendInfo(
                id="openai_compat",
                label_vi="OpenAI-Compatible API",
                label_en="OpenAI-Compatible API",
                kind="api_llm",
                available=bool(openai_ep and _api_key_for_openai()),
                selected_model=cfg.model_for("openai_compat"),
                detail=f"{openai_ep} (configured)" if openai_ep else "not probed",
                protocol="openai_chat",
                has_api_key=bool(_api_key_for_openai()),
            )
        for prof in cfg.providers:
            custom_prov_infos.append(
                _probe_custom_provider(
                    prof,
                    PROBE_HTTP_TIMEOUT_S,
                    probe_network=False,
                    preferred_model=cfg.model_for(prof.id),
                )
            )

    if should_probe_anth:
        anth_tok = _api_key_for_anthropic()
        anth_ep = cfg.endpoint or "https://api.anthropic.com/v1"
        anth_models = _merge_unique_models(
            (cfg.model_for("anthropic_compat"),) if cfg.model_for("anthropic_compat") else (),
            ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-5"),
        )
        anth_info = AdvisorBackendInfo(
            id="anthropic_compat",
            label_vi="Anthropic-Compatible API",
            label_en="Anthropic-Compatible API",
            kind="api_llm",
            available=bool(anth_tok),
            models=anth_models,
            selected_model=cfg.model_for("anthropic_compat") or anth_models[0],
            detail=f"{anth_ep} (anthropic)",
            protocol="anthropic",
            has_api_key=bool(anth_tok),
        )

    if ollama_info is None and include_unavailable:
        ollama_info = AdvisorBackendInfo(
            id="ollama",
            label_vi="Ollama (Model cục bộ)",
            label_en="Ollama (Local LLM)",
            kind="local_llm",
            available=False,
            detail="not installed",
            protocol="ollama",
        )
    if openai_info is None and include_unavailable:
        openai_info = AdvisorBackendInfo(
            id="openai_compat",
            label_vi="OpenAI-Compatible API",
            label_en="OpenAI-Compatible API",
            kind="api_llm",
            available=False,
            detail="not configured",
            protocol="openai_chat",
        )

    # Put live auto-detected 9Router at top priority (just like Orca) so fast HTTP routing wins.
    if router_info is not None:
        discovered.insert(0, router_info)
    if ollama_info is not None:
        discovered.append(ollama_info)
    if lmstudio_info is not None:
        discovered.append(lmstudio_info)
    if openai_info is not None:
        discovered.append(openai_info)
    if anth_info is not None:
        discovered.append(anth_info)
    discovered.extend(custom_prov_infos)

    result = (
        tuple(discovered)
        if include_unavailable
        else tuple(b for b in discovered if b.available)
    )
    with _PROBE_LOCK:
        _PROBE_CACHE[cache_key] = (time.monotonic(), result)
    return result


# ---------------------------------------------------------------------------
# Read-Only Evidence Extraction (Context Sampler)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArtifactEvidence:
    """Bounded, secret-redacted semantic evidence dossier for one AI artifact."""

    node_id: str
    agent: str
    agent_label: str
    name: str
    kind: str
    size: int
    files: int
    age_hours: float
    workspace_path: str | None
    workspace_exists: bool | None
    is_active: bool
    is_subagent: bool
    is_protected: bool
    heuristic_score: int
    heuristic_recommendation: str
    signals: tuple[str, ...]
    bloat_ratio: float
    knowledge_ratio: float
    binary_ratio: float
    sample_files: tuple[tuple[str, int], ...] = ()
    doc_headings: tuple[str, ...] = ()
    checklist_done: int = 0
    checklist_open: int = 0
    completion_markers: tuple[str, ...] = ()
    wip_markers: tuple[str, ...] = ()
    transcript_preview: str = ""
    git_dirty: bool | None = None
    git_info: str = ""
    worktree_stub: bool = False
    own_checklist_open: int = 0
    redacted_secrets_count: int = 0

    def prompt_dict(self) -> dict[str, Any]:
        """Compact JSON representation sent to an AI model (no full absolute paths)."""
        ws_name = os.path.basename(self.workspace_path) if self.workspace_path else None
        return {
            "node_id": self.node_id,
            "agent": self.agent,
            "name": self.name[:120],
            "kind": self.kind,
            "size_mb": round(self.size / (1024 * 1024), 2),
            "files": self.files,
            "age_hours": round(self.age_hours, 1),
            "workspace_name": ws_name,
            "workspace_exists": self.workspace_exists,
            "is_active": self.is_active,
            "is_subagent": self.is_subagent,
            "is_protected": self.is_protected,
            "heuristic_score": self.heuristic_score,
            "heuristic_recommendation": self.heuristic_recommendation,
            "bloat_pct": int(round(self.bloat_ratio * 100)),
            "knowledge_pct": int(round(self.knowledge_ratio * 100)),
            "signals": list(self.signals[:10]),
            "top_files": [
                {"rel": rel, "kb": round(sz / 1024, 1)} for rel, sz in self.sample_files[:8]
            ],
            "doc_headings": list(self.doc_headings[:6]),
            "checklist_done": self.checklist_done,
            "checklist_open": self.checklist_open,
            "completion_markers": list(self.completion_markers[:5]),
            "wip_markers": list(self.wip_markers[:5]),
            "git_dirty": self.git_dirty,
            "git_info": self.git_info[:140],
            "worktree_stub": self.worktree_stub,
            "preview": self.transcript_preview[:700],
        }


def _read_bounded_text(path: str, max_bytes: int = _MAX_READ_BYTES) -> str:
    try:
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        if (attrs & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(st.st_mode):
            return ""
        if not stat.S_ISREG(st.st_mode):
            return ""
        size = st.st_size
        with open(path, "rb") as fh:
            if size <= max_bytes:
                raw = fh.read(max_bytes)
            else:
                half = max_bytes // 2
                head = fh.read(half)
                fh.seek(max(0, size - half))
                tail = fh.read(half)
                raw = head + b"\n...\n" + tail
        return raw.decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _is_boilerplate_prompt(text: str) -> bool:
    low = text.lstrip().lower()
    return low.startswith(
        (
            "# agents.md",
            "<instructions>",
            "<system_instruction>",
            "<environment_context>",
            "<multi_agent_",
            "you are codex",
            "## memory",
            "# agent rules",
        )
    )


def _extract_content_text(val: Any) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content") or item.get("input_text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
            if len(parts) >= 2:
                break
        return " ".join(parts)
    if isinstance(val, dict):
        return _extract_content_text(val.get("content") or val.get("text") or val.get("prompt"))
    return ""


def _extract_jsonl_obj_message(obj: dict[str, Any]) -> tuple[str, str] | None:
    """Extract ``(role, text)`` from Codex, Claude Code, Copilot, or generic JSONL record."""
    rec_type = str(obj.get("type", "")).lower()
    if rec_type in ("session_meta", "world_state", "turn_context", "additional_tools", "reasoning"):
        return None

    # 1. Codex format: {"type":"response_item","payload":{"role":...,"content":[...]}}
    payload = obj.get("payload")
    if isinstance(payload, dict):
        role = str(payload.get("role", "")).lower()
        ptype = str(payload.get("type", "")).lower()
        if role in ("developer", "system") or ptype in ("additional_tools", "reasoning"):
            return None
        if role in ("user", "assistant"):
            txt = _extract_content_text(payload.get("content") or payload.get("message"))
            if len(txt) >= 8 and not _is_boilerplate_prompt(txt):
                return role, txt[:240]

    # 2. Claude Code format: {"type": "user"|"assistant", "message": {"role": ..., "content": ...}}
    msg = obj.get("message")
    if isinstance(msg, dict):
        role = str(msg.get("role", rec_type)).lower()
        if role in ("user", "assistant"):
            txt = _extract_content_text(msg.get("content") or msg.get("text"))
            if len(txt) >= 8 and not _is_boilerplate_prompt(txt):
                return role, txt[:240]

    # 3. Copilot / event format: {"type": "...", "data": {"prompt"|"content"|"message": ...}}
    data = obj.get("data")
    if isinstance(data, dict):
        txt = _extract_content_text(
            data.get("prompt") or data.get("content") or data.get("message") or data.get("summary")
        )
        if len(txt) >= 8 and not _is_boilerplate_prompt(txt):
            role = "user" if "user" in rec_type or data.get("prompt") else "assistant"
            return role, txt[:240]

    # 4. Generic flat JSONL keys
    for key in ("prompt", "content", "message", "summary", "title", "text"):
        val = obj.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            if len(stripped) >= 8 and not _is_boilerplate_prompt(stripped):
                role = str(obj.get("role", "user" if key == "prompt" else "note")).lower()
                return role, stripped[:240]
    return None


def _extract_jsonl_intent(text: str) -> str:
    """Pull compact first user prompt & last assistant message from JSONL text."""
    snippets: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        with contextlib.suppress(ValueError, TypeError, RecursionError):
            obj = json.loads(line)
            if not isinstance(obj, dict):
                continue
            extracted = _extract_jsonl_obj_message(obj)
            if extracted is not None:
                role, msg_txt = extracted
                snippets.append(f"{role}: {' '.join(msg_txt.split())[:200]}")
            if len(snippets) >= 4:
                break
    if not snippets:
        clean = " ".join(text.split())
        return clean[:450]
    return " | ".join(snippets)[:650]


def _extract_jsonl_file_intent(path: str) -> tuple[str, int, set[str], set[str]]:
    """Stream head & newline-aligned tail of a JSONL/log file to extract real intent."""
    done_m: set[str] = set()
    wip_m: set[str] = set()
    redacted_hits = 0
    head_msgs: list[str] = []
    tail_msgs: list[str] = []
    try:
        st = os.lstat(path)
        attrs = getattr(st, "st_file_attributes", 0)
        if (attrs & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(st.st_mode):
            return "", 0, done_m, wip_m
        if not stat.S_ISREG(st.st_mode):
            return "", 0, done_m, wip_m
        size = st.st_size
        is_jsonl = path.lower().endswith(".jsonl")
        if not is_jsonl:
            raw_txt = _read_bounded_text(path, max_bytes=12_288)
            safe_txt, hits = redact_secrets(raw_txt)
            redacted_hits += hits
            for m in _DONE_RE.findall(safe_txt):
                done_m.add(m.lower())
            for m in _WIP_RE.findall(safe_txt):
                wip_m.add(m.lower())
            return _extract_jsonl_intent(safe_txt), redacted_hits, done_m, wip_m

        with open(path, "rb") as fh:
            # 1. Stream head lines up to 384 KB to get past giant system/AGENTS.md headers.
            bytes_read = 0
            while bytes_read < _MAX_JSONL_HEAD_BYTES and len(head_msgs) < 2:
                raw_line = fh.readline(131_072)
                if not raw_line:
                    break
                bytes_read += len(raw_line)
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line.startswith("{"):
                    continue
                with contextlib.suppress(ValueError, TypeError, RecursionError):
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        extracted = _extract_jsonl_obj_message(obj)
                        if extracted is not None:
                            role, txt = extracted
                            safe_t, hits = redact_secrets(txt)
                            redacted_hits += hits
                            for m in _DONE_RE.findall(safe_t):
                                done_m.add(m.lower())
                            for m in _WIP_RE.findall(safe_t):
                                wip_m.add(m.lower())
                            head_msgs.append(f"{role}: {' '.join(safe_t.split())[:200]}")

            # 2. Read newline-aligned tail (up to 48 KB) to get final outcome / reply.
            if size > bytes_read:
                seek_pos = max(bytes_read, size - _MAX_JSONL_TAIL_BYTES)
                fh.seek(seek_pos)
                tail_raw = fh.read(_MAX_JSONL_TAIL_BYTES)
                tail_lines = tail_raw.split(b"\n")
                if seek_pos > 0 and len(tail_lines) > 1:
                    tail_lines = tail_lines[1:]  # Drop partial leading line
                for raw_line in reversed(tail_lines):
                    line = raw_line.decode("utf-8", errors="ignore").strip()
                    if not line.startswith("{"):
                        continue
                    with contextlib.suppress(ValueError, TypeError, RecursionError):
                        obj = json.loads(line)
                        if isinstance(obj, dict):
                            extracted = _extract_jsonl_obj_message(obj)
                            if extracted is not None:
                                role, txt = extracted
                                safe_t, hits = redact_secrets(txt)
                                redacted_hits += hits
                                for m in _DONE_RE.findall(safe_t):
                                    done_m.add(m.lower())
                                for m in _WIP_RE.findall(safe_t):
                                    wip_m.add(m.lower())
                                tail_msgs.append(f"{role}: {' '.join(safe_t.split())[:200]}")
                                if len(tail_msgs) >= 2:
                                    break
    except OSError:
        return "", 0, done_m, wip_m

    combined: list[str] = list(head_msgs)
    for tm in reversed(tail_msgs):
        if tm not in combined:
            combined.append(tm)
    return " | ".join(combined)[:650], redacted_hits, done_m, wip_m


def _locate_git_repo_in_worktree(path: str) -> str | None:
    """Find a git worktree root at *path* or an immediate non-reparse child (Codex layout)."""
    if not os.path.isdir(path):
        return None
    if os.path.exists(os.path.join(path, ".git")):
        return path
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                attrs = getattr(st, "st_file_attributes", 0)
                if is_reparse(entry, attrs) or not stat.S_ISDIR(st.st_mode):
                    continue
                if entry.name.lower() in _SKIP_SAMPLE_DIRS:
                    continue
                if os.path.exists(os.path.join(entry.path, ".git")):
                    return entry.path
    except OSError:
        return None
    return None


def _is_abandoned_worktree_stub(path: str) -> bool:
    """Return True if a worktree dir has no .git and only contains node_modules/caches."""
    if not os.path.isdir(path):
        return False
    stub_names = frozenset({"node_modules", ".pnpm", ".cache", "dist", "build", ".tmp", "tmp"})
    found_stub = False
    stack: list[tuple[str, int]] = [(path, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    low = entry.name.lower()
                    if low == ".git":
                        return False
                    if low in stub_names:
                        found_stub = True
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        return False
                    if stat.S_ISDIR(st.st_mode) and depth < 1:
                        stack.append((entry.path, depth + 1))
                    else:
                        return False
        except OSError:
            return False
    return found_stub


def _inspect_git_worktree(path: str) -> tuple[bool | None, str, bool]:
    """Inspect a worktree read-only: ``(git_dirty, git_info, is_stub_only)``."""
    repo = _locate_git_repo_in_worktree(path)
    if repo is None:
        return None, "", _is_abandoned_worktree_stub(path)
    git_exe = shutil.which("git")
    if not git_exe:
        return None, "", False
    dirty: bool | None = None
    info = ""
    try:
        proc = subprocess.run(
            [git_exe, "-C", repo, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3.0,
            shell=False,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
        if proc.returncode == 0:
            dirty = bool((proc.stdout or "").strip())
    except (subprocess.SubprocessError, OSError):
        dirty = None

    try:
        log_proc = subprocess.run(
            [git_exe, "-C", repo, "log", "-1", "--format=%D | %s"],
            capture_output=True,
            text=True,
            timeout=2.5,
            shell=False,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
        if log_proc.returncode == 0:
            safe_info, _ = redact_secrets((log_proc.stdout or "").strip())
            info = " ".join(safe_info.split())[:140]
    except (subprocess.SubprocessError, OSError):
        info = ""
    return dirty, info, False


def _check_git_worktree_dirty(path: str) -> bool | None:
    """Run read-only ``git status --porcelain`` with ``shell=False``."""
    dirty, _info, _stub = _inspect_git_worktree(path)
    return dirty


def _read_agy_db_summary(base_dir: str, sid: str) -> tuple[str, str, int, str]:
    """Read ``(title, preview, step_count, status)`` from Antigravity SQLite DB read-only."""
    db_path = os.path.join(base_dir, "conversation_summaries.db")
    if not Path(db_path).is_file():
        return "", "", 0, ""
    try:
        with _open_sqlite_ro(db_path, timeout=1.0) as con:
            row = con.execute(
                "SELECT title, preview, step_count, status FROM conversation_summaries "
                "WHERE conversation_id = ?",
                (sid,),
            ).fetchone()
            if row is not None:
                title = str(row[0] or "").strip()[:120]
                preview = str(row[1] or "").strip()[:300]
                steps = int(row[2] or 0)
                status = str(row[3] or "").strip()
                return title, preview, steps, status
    except Exception:
        return "", "", 0, ""
    return "", "", 0, ""


def extract_artifact_evidence(artifact: AgentArtifact) -> ArtifactEvidence:
    """Inspect *artifact* read-only and build a compact, secret-redacted dossier."""
    path = artifact.path
    sample_files: list[tuple[str, int]] = []
    doc_candidates: list[tuple[int, str, bool]] = []  # (priority, path, is_own)
    jsonl_candidates: list[tuple[int, str]] = []
    headings: list[str] = []
    done_cnt = 0
    open_cnt = 0
    own_open_cnt = 0
    done_markers: set[str] = set()
    wip_markers: set[str] = set()
    redacted_count = 0
    preview_parts: list[str] = []

    try:
        root_st = os.lstat(path)
        root_attrs = getattr(root_st, "st_file_attributes", 0)
        is_link = bool(root_attrs & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(root_st.st_mode)
    except OSError:
        root_st = None
        is_link = True

    if root_st is not None and not is_link:
        if stat.S_ISREG(root_st.st_mode):
            leaf = os.path.basename(path)
            sample_files.append((leaf, root_st.st_size))
            low = leaf.lower()
            if low.endswith((".md", ".txt", ".yaml", ".yml", ".toml")):
                doc_candidates.append((0, path, True))
            elif low.endswith((".jsonl", ".log", ".json")):
                jsonl_candidates.append((root_st.st_size, path))
        elif stat.S_ISDIR(root_st.st_mode):
            stack: list[tuple[str, int]] = [(path, 0)]
            walked = 0
            while stack and walked < 600:
                cur, depth = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            walked += 1
                            if walked > 600:
                                break
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            attrs = getattr(st, "st_file_attributes", 0)
                            if is_reparse(entry, attrs):
                                continue
                            low = entry.name.lower()
                            if stat.S_ISDIR(st.st_mode):
                                if low in _SKIP_SAMPLE_DIRS:
                                    continue
                                if depth < 3:
                                    stack.append((entry.path, depth + 1))
                                continue
                            if not stat.S_ISREG(st.st_mode):
                                continue
                            rel = os.path.relpath(entry.path, path)
                            sample_files.append((rel, st.st_size))
                            if low.endswith((".md", ".markdown", ".txt", ".yaml", ".yml")):
                                prio = (
                                    _DOC_PRIORITY_NAMES.index(low)
                                    if low in _DOC_PRIORITY_NAMES
                                    else 50
                                )
                                doc_candidates.append((prio, entry.path, True))
                            elif low.endswith((".jsonl", ".json", ".log")):
                                jsonl_candidates.append((st.st_size, entry.path))
                except OSError:
                    continue

    # Antigravity linked session enrichment: inspect conversation_summaries.db and
    # sibling brain/<session_id>/*.md when the artifact is a .db/.pb or .system_generated.
    if (
        artifact.agent == "antigravity"
        and artifact.session_base_dir
        and artifact.session_id
    ):
        db_title, db_prev, db_steps, db_status = _read_agy_db_summary(
            artifact.session_base_dir, artifact.session_id
        )
        if db_title:
            safe_t, hits = redact_secrets(db_title)
            redacted_count += hits
            if safe_t and safe_t not in headings:
                headings.append(safe_t[:90])
        if db_prev:
            safe_p, hits = redact_secrets(db_prev)
            redacted_count += hits
            if safe_p:
                meta_lbl = f"[summary_db steps={db_steps} {db_status}] {safe_p}"
                preview_parts.append(meta_lbl[:320])
        sib_brain = os.path.join(artifact.session_base_dir, "brain", artifact.session_id)
        if os.path.isdir(sib_brain) and os.path.normcase(os.path.abspath(sib_brain)) != (
            os.path.normcase(os.path.abspath(path))
        ):
            is_surgical_bloat = artifact.kind in ("generated_bloat", "temp_cache")
            try:
                with os.scandir(sib_brain) as it:
                    for entry in it:
                        low = entry.name.lower()
                        if low.endswith((".md", ".markdown")) and entry.is_file(
                            follow_symlinks=False
                        ):
                            prio = (
                                _DOC_PRIORITY_NAMES.index(low)
                                if low in _DOC_PRIORITY_NAMES
                                else 40
                            )
                            # Sibling docs inform topic; for whole-session .db/.pb they count
                            # as own task state, whereas for surgical .system_generated they do not.
                            doc_candidates.append((prio + 1, entry.path, not is_surgical_bloat))
            except OSError:
                pass

    sample_files.sort(key=lambda pair: (-pair[1], pair[0]))
    doc_candidates.sort(key=lambda item: (item[0], item[1]))
    jsonl_candidates.sort(key=lambda pair: -pair[0])

    for _prio, doc_path, is_own in doc_candidates[:4]:
        raw_txt = _read_bounded_text(doc_path, max_bytes=12_288)
        if not raw_txt:
            continue
        safe_txt, hits = redact_secrets(raw_txt)
        redacted_count += hits
        done_cnt += len(_CHECK_DONE_RE.findall(safe_txt))
        o_hits = len(_CHECK_OPEN_RE.findall(safe_txt))
        open_cnt += o_hits
        if is_own:
            own_open_cnt += o_hits
        for m in _DONE_RE.findall(safe_txt):
            done_markers.add(m.lower())
        for m in _WIP_RE.findall(safe_txt):
            wip_markers.add(m.lower())
        for h in _HEADING_RE.findall(safe_txt):
            cleaned_h = h.strip()[:90]
            if cleaned_h and cleaned_h not in headings:
                headings.append(cleaned_h)
            if len(headings) >= _MAX_DOC_HEADINGS:
                break
        if len(preview_parts) < 2:
            compact = " ".join(safe_txt.split())[:350]
            if compact:
                preview_parts.append(f"[{os.path.basename(doc_path)}] {compact}")

    for _sz, jpath in jsonl_candidates[:2]:
        intent, hits, j_done, j_wip = _extract_jsonl_file_intent(jpath)
        redacted_count += hits
        done_markers.update(j_done)
        wip_markers.update(j_wip)
        if intent:
            preview_parts.append(f"[{os.path.basename(jpath)}] {intent}")

    if artifact.kind == "worktree":
        git_dirty, git_info, worktree_stub = _inspect_git_worktree(path)
    else:
        git_dirty, git_info, worktree_stub = None, "", False
    combined_preview = " || ".join(preview_parts)[:_MAX_SNIPPET_CHARS]

    return ArtifactEvidence(
        node_id=artifact.node_id,
        agent=artifact.agent,
        agent_label=artifact.agent_label,
        name=artifact.name,
        kind=artifact.kind,
        size=artifact.size,
        files=artifact.files,
        age_hours=artifact.age_hours,
        workspace_path=artifact.workspace_path,
        workspace_exists=artifact.workspace_exists,
        is_active=artifact.is_active,
        is_subagent=artifact.is_subagent,
        is_protected=artifact.is_protected,
        heuristic_score=artifact.score,
        heuristic_recommendation=artifact.recommendation,
        signals=artifact.signals,
        bloat_ratio=artifact.profile.bloat_ratio,
        knowledge_ratio=artifact.profile.knowledge_ratio,
        binary_ratio=artifact.profile.binary_ratio,
        sample_files=tuple(sample_files[:_MAX_SAMPLE_FILES]),
        doc_headings=tuple(headings[:_MAX_DOC_HEADINGS]),
        checklist_done=done_cnt,
        checklist_open=open_cnt,
        completion_markers=tuple(sorted(done_markers)[:6]),
        wip_markers=tuple(sorted(wip_markers)[:6]),
        transcript_preview=combined_preview,
        git_dirty=git_dirty,
        git_info=git_info,
        worktree_stub=worktree_stub,
        own_checklist_open=own_open_cnt,
        redacted_secrets_count=redacted_count,
    )


# ---------------------------------------------------------------------------
# Verdict Model, Deep Semantic Baseline, and Hard Safety Guardrails
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AiVerdict:
    """Structured AI / Agent decision + deletion impact prediction for one artifact."""

    node_id: str
    verdict: str  # "safe_clean" | "review" | "keep"
    confidence: int  # 0..100
    risk_level: str  # "low" | "medium" | "high"
    summary_vi: str
    summary_en: str
    prediction_vi: str
    prediction_en: str
    action_vi: str
    action_en: str
    backend_used: str
    model_used: str = ""
    guard_clamped: bool = False
    guard_note_vi: str = ""
    guard_note_en: str = ""
    evidence_highlights: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "verdict": self.verdict,
            "confidence": self.confidence,
            "risk_level": self.risk_level,
            "summary_vi": self.summary_vi,
            "summary_en": self.summary_en,
            "prediction_vi": self.prediction_vi,
            "prediction_en": self.prediction_en,
            "action_vi": self.action_vi,
            "action_en": self.action_en,
            "backend_used": self.backend_used,
            "model_used": self.model_used,
            "guard_clamped": self.guard_clamped,
            "guard_note_vi": self.guard_note_vi,
            "guard_note_en": self.guard_note_en,
            "evidence_highlights": list(self.evidence_highlights),
        }


@dataclass
class AdvisorRunResult:
    """Output of an AI Advisor run over a batch of artifacts."""

    backend_requested: str
    backend_used: str
    backend_label_vi: str = ""
    backend_label_en: str = ""
    model_used: str = ""
    fallback_reason: str | None = None
    elapsed_s: float = 0.0
    cancelled: bool = False
    verdicts: dict[str, AiVerdict] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        safe_c = sum(1 for v in self.verdicts.values() if v.verdict == "safe_clean")
        rev_c = sum(1 for v in self.verdicts.values() if v.verdict == "review")
        keep_c = sum(1 for v in self.verdicts.values() if v.verdict == "keep")
        clamped_c = sum(1 for v in self.verdicts.values() if v.guard_clamped)
        return {
            "backend_requested": self.backend_requested,
            "backend_used": self.backend_used,
            "backend_label_vi": self.backend_label_vi or self.backend_used,
            "backend_label_en": self.backend_label_en or self.backend_used,
            "model_used": self.model_used,
            "fallback_reason": self.fallback_reason,
            "elapsed_s": round(self.elapsed_s, 3),
            "cancelled": self.cancelled,
            "analyzed_count": len(self.verdicts),
            "safe_count": safe_c,
            "review_count": rev_c,
            "keep_count": keep_c,
            "guard_clamped_count": clamped_c,
            "verdicts": {nid: v.as_dict() for nid, v in self.verdicts.items()},
        }


def _build_highlights(ev: ArtifactEvidence) -> tuple[str, ...]:
    out: list[str] = []
    if ev.doc_headings:
        out.append(f"Doc: {ev.doc_headings[0]}")
    if ev.checklist_done or ev.checklist_open:
        out.append(f"Tasks: {ev.checklist_done} done / {ev.checklist_open} open")
    if ev.git_dirty is True:
        out.append("Git: uncommitted changes")
    elif ev.git_dirty is False:
        out.append("Git: clean worktree")
    elif ev.worktree_stub:
        out.append("Abandoned node_modules stub")
    if ev.git_info:
        out.append(f"Commit: {ev.git_info[:64]}")
    if ev.workspace_exists is False:
        out.append("Orphaned workspace")
    if ev.bloat_ratio >= 0.75:
        out.append(f"{int(round(ev.bloat_ratio * 100))}% generated")
    if ev.knowledge_ratio >= 0.25:
        out.append(f"{int(round(ev.knowledge_ratio * 100))}% docs/notes")
    return tuple(out[:5])


def _neutral_action_for_verdict(verdict: str) -> tuple[str, str]:
    if verdict == "safe_clean":
        return "Có thể dọn an toàn.", "Safe to clean."
    if verdict == "keep":
        return "Giữ lại.", "Keep."
    return "Cần xem xét trước khi xoá.", "Review before deleting."


def apply_safety_guardrails(verdict: AiVerdict, ev: ArtifactEvidence) -> AiVerdict:
    """Enforce non-negotiable safety invariants over any LLM/agent verdict."""
    if ev.is_active and verdict.verdict != "keep":
        return AiVerdict(
            node_id=verdict.node_id,
            verdict="keep",
            confidence=99,
            risk_level="high",
            summary_vi=verdict.summary_vi,
            summary_en=verdict.summary_en,
            prediction_vi="Đang có khoá/ghi dữ liệu trực tiếp — bị khoá bảo vệ bởi Guard.",
            prediction_en="Live session lock or recent write detected — clamped by safety guard.",
            action_vi="Giữ lại (Guard đã chặn xoá nhầm).",
            action_en="Keep (clamped by safety guard).",
            backend_used=verdict.backend_used,
            model_used=verdict.model_used,
            guard_clamped=True,
            guard_note_vi="Guard chặn khuyến nghị xoá vì phiên đang chạy.",
            guard_note_en="Safety guard overrode deletion because the session is active.",
            evidence_highlights=verdict.evidence_highlights,
        )

    if ev.is_protected and verdict.verdict != "keep":
        return AiVerdict(
            node_id=verdict.node_id,
            verdict="keep",
            confidence=99,
            risk_level="high",
            summary_vi=verdict.summary_vi,
            summary_en=verdict.summary_en,
            prediction_vi="Đường dẫn nằm trong danh sách bảo vệ Guard/loại trừ.",
            prediction_en="Path is Guard-protected or excluded by the user.",
            action_vi="Giữ lại (Guard đã chặn).",
            action_en="Keep (Guard protected).",
            backend_used=verdict.backend_used,
            model_used=verdict.model_used,
            guard_clamped=True,
            guard_note_vi="Guard chặn khuyến nghị xoá vùng được bảo vệ.",
            guard_note_en="Safety guard overrode deletion of a protected path.",
            evidence_highlights=verdict.evidence_highlights,
        )

    if ev.kind == "worktree" and ev.git_dirty is True and verdict.verdict != "keep":
        return AiVerdict(
            node_id=verdict.node_id,
            verdict="keep",
            confidence=96,
            risk_level="high",
            summary_vi=verdict.summary_vi,
            summary_en=verdict.summary_en,
            prediction_vi="Phát hiện thay đổi Git chưa commit — xoá sẽ mất code!",
            prediction_en="Uncommitted git changes detected — deleting would lose code!",
            action_vi="Giữ lại và commit/stash trước.",
            action_en="Keep and commit/stash first.",
            backend_used=verdict.backend_used,
            model_used=verdict.model_used,
            guard_clamped=True,
            guard_note_vi="Guard chặn xoá vì git worktree còn thay đổi chưa commit.",
            guard_note_en="Safety guard locked worktree due to uncommitted git edits.",
            evidence_highlights=verdict.evidence_highlights,
        )

    if (
        verdict.verdict != "keep"
        and ev.kind not in ("generated_bloat", "temp_cache")
        and (ev.kind == "knowledge_store" or ev.knowledge_ratio >= 0.45)
    ):
        return AiVerdict(
            node_id=verdict.node_id,
            verdict="keep",
            confidence=94,
            risk_level="high",
            summary_vi=verdict.summary_vi,
            summary_en=verdict.summary_en,
            prediction_vi="Chứa kho tri thức / tài liệu .md quan trọng — không tự tái tạo được.",
            prediction_en="Contains curated knowledge / .md docs that cannot be regenerated.",
            action_vi="Giữ lại (Guard đã khoá kho tri thức).",
            action_en="Keep (knowledge store locked by safety guard).",
            backend_used=verdict.backend_used,
            model_used=verdict.model_used,
            guard_clamped=True,
            guard_note_vi="Guard khoá thành Giữ lại để không xoá nhầm kho tri thức/tài liệu.",
            guard_note_en="Safety guard locked curated knowledge store as Keep.",
            evidence_highlights=verdict.evidence_highlights,
        )

    effective_open = (
        ev.own_checklist_open
        if ev.kind in ("generated_bloat", "temp_cache")
        else ev.checklist_open
    )
    if verdict.verdict == "safe_clean" and effective_open > 0:
        return AiVerdict(
            node_id=verdict.node_id,
            verdict="review",
            confidence=min(verdict.confidence, 75),
            risk_level="medium",
            summary_vi=verdict.summary_vi,
            summary_en=verdict.summary_en,
            prediction_vi=verdict.prediction_vi,
            prediction_en=verdict.prediction_en,
            action_vi="Cần kiểm tra thủ công (còn đầu việc [ ] chưa xong).",
            action_en="Manual review required (contains unfinished [ ] checklist tasks).",
            backend_used=verdict.backend_used,
            model_used=verdict.model_used,
            guard_clamped=True,
            guard_note_vi="Guard hạ từ An toàn -> Xem xét vì còn đầu việc [ ] chưa hoàn tất.",
            guard_note_en="Safety guard downgraded safe_clean to review due to open [ ] tasks.",
            evidence_highlights=verdict.evidence_highlights,
        )

    return verdict


# ---------------------------------------------------------------------------
# Prompt Builder & Strict JSON Parser for Real LLM / Agent Backends
# ---------------------------------------------------------------------------


def _build_advisor_prompt(evidences: Sequence[ArtifactEvidence]) -> str:
    payload = [ev.prompt_dict() for ev in evidences]
    schema_hint = (
        '{"items":[{"node_id":"<id>","verdict":"safe_clean|review|keep",'
        '"confidence":0-100,"risk_level":"low|medium|high",'
        '"summary_vi":"<1 concise Vietnamese sentence describing what this brain/session is>",'
        '"summary_en":"<1 concise English sentence describing what this brain/session is>",'
        '"prediction_vi":"<1 concise Vietnamese sentence predicting impact if deleted>",'
        '"prediction_en":"<1 concise English sentence predicting impact if deleted>",'
        '"action_vi":"<short Vietnamese action recommendation>",'
        '"action_en":"<short English action recommendation>"}]}'
    )
    return (
        "You are a cautious Windows Disk CleanUp AI Brain Safety Analyst.\n"
        "Analyze each AI agent brain/session/cache artifact below from its metadata, "
        "file composition, checklist completion, git status, and redacted preview.\n"
        "Rules:\n"
        "0. Do NOT call any tools, read_file, grep, web search, or shell commands — "
        "all required metadata and redacted previews are already provided inline below. "
        "Respond immediately in a single turn.\n"
        "1. NEVER mark active sessions (is_active=true), protected paths (is_protected=true), "
        "dirty git worktrees (git_dirty=true), or sessions with unfinished tasks/valuable docs "
        "as safe_clean — mark them keep or review.\n"
        "2. Pure machine-generated logs/steps/temp caches from idle sessions (generated_bloat, "
        "temp_cache), orphaned workspaces without open tasks, and clean finished subagent/worktree "
        "artifacts can be safe_clean.\n"
        "3. Explain clearly WHAT each item contains and PREDICT WHAT HAPPENS if deleted, "
        "so the user never deletes important work by mistake.\n"
        "4. Respond with STRICT RAW JSON ONLY (no markdown prose outside JSON) matching:\n"
        f"{schema_hint}\n\n"
        "Artifacts JSON:\n"
        + json.dumps(payload, ensure_ascii=False)
    )


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Recover the outermost JSON object from raw LLM/CLI stdout (strips ``<think>``)."""
    text = re.sub(r"<think>[\s\S]*?</think>", "", raw_text, flags=re.IGNORECASE).strip()
    if not text:
        return None
    # Strip markdown ```json ... ``` fence if present.
    fence = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", text, flags=re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    with contextlib.suppress(ValueError, TypeError, RecursionError):
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        with contextlib.suppress(ValueError, TypeError, RecursionError):
            obj = json.loads(text[start : end + 1])
            if isinstance(obj, dict):
                return obj
    return None


def _parse_verdicts_from_json(
    raw_text: str,
    evidences: Mapping[str, ArtifactEvidence],
    *,
    backend_used: str,
    model_used: str,
) -> dict[str, AiVerdict]:
    parsed = _extract_json_object(raw_text)
    if parsed is None:
        raise ValueError("model did not return a valid JSON object")
    raw_items = parsed.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("model JSON missing 'items' list")

    out: dict[str, AiVerdict] = {}
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        nid = str(entry.get("node_id", "")).strip()
        if nid not in evidences:
            continue
        ev = evidences[nid]
        v_raw = str(entry.get("verdict", "")).strip().lower()
        verdict_val = v_raw if v_raw in ("safe_clean", "review", "keep") else "review"
        r_raw = str(entry.get("risk_level", "")).strip().lower()
        if verdict_val == "safe_clean":
            default_risk = "low"
        elif verdict_val == "keep":
            default_risk = "high"
        else:
            default_risk = "medium"
        risk_val = r_raw if r_raw in ("low", "medium", "high") else default_risk
        conf = _clamp_int(entry.get("confidence"), 75, low=0, high=100)
        act_vi_def, act_en_def = _neutral_action_for_verdict(verdict_val)

        def _pick_str(src: Mapping[str, Any], key: str, fallback: str) -> str:
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return " ".join(val.strip().split())[:280]
            return fallback

        sum_en = _pick_str(entry, "summary_en", ev.name)
        sum_vi = _pick_str(entry, "summary_vi", sum_en)
        pred_en = _pick_str(entry, "prediction_en", "")
        pred_vi = _pick_str(entry, "prediction_vi", pred_en)

        raw_verdict = AiVerdict(
            node_id=nid,
            verdict=verdict_val,
            confidence=conf,
            risk_level=risk_val,
            summary_vi=sum_vi,
            summary_en=sum_en,
            prediction_vi=pred_vi,
            prediction_en=pred_en,
            action_vi=_pick_str(entry, "action_vi", act_vi_def),
            action_en=_pick_str(entry, "action_en", act_en_def),
            backend_used=backend_used,
            model_used=model_used,
            evidence_highlights=_build_highlights(ev),
        )
        out[nid] = apply_safety_guardrails(raw_verdict, ev)

    if not out:
        raise ValueError("model JSON contained no matching node_ids")
    return out


# ---------------------------------------------------------------------------
# Backend Runners (Ollama, OpenAI-Compat, Claude CLI, Codex CLI, Gemini CLI)
# ---------------------------------------------------------------------------


def _run_ollama(
    prompt: str,
    *,
    endpoint: str,
    model: str,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> tuple[str, str]:
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorCancelledError("Ollama request cancelled")
    base = endpoint.rstrip("/") if endpoint else DEFAULT_OLLAMA_URL
    chosen_model = model
    if not chosen_model:
        info = _probe_ollama(base, min(3.0, timeout_s), cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise AdvisorCancelledError("Ollama request cancelled")
        if not info.available or not info.selected_model:
            raise RuntimeError("Ollama has no local models available")
        chosen_model = info.selected_model
    post_kwargs: dict[str, Any] = {"timeout_s": timeout_s}
    if cancel_event is not None:
        post_kwargs["cancel_event"] = cancel_event
    resp = _http_post_json(
        f"{base}/api/chat",
        {
            "model": chosen_model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
            "messages": [{"role": "user", "content": prompt}],
        },
        **post_kwargs,
    )
    msg = resp.get("message", {}) if isinstance(resp, dict) else {}
    content = str(msg.get("content", "")) if isinstance(msg, dict) else ""
    if not content.strip():
        raise RuntimeError("Ollama returned empty response")
    return content, chosen_model


def _extract_responses_text(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    top = resp.get("output_text")
    if isinstance(top, str) and top.strip():
        return top
    parts: list[str] = []
    out_list = resp.get("output", [])
    if isinstance(out_list, list):
        for item in out_list:
            if not isinstance(item, dict):
                continue
            content = item.get("content", [])
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict):
                        txt = blk.get("text")
                        if isinstance(txt, str) and txt.strip():
                            parts.append(txt)
    return "\n".join(parts).strip()


def _run_openai_responses(
    prompt: str,
    *,
    endpoint: str,
    model: str,
    timeout_s: float,
    api_key: str = "",
    cancel_event: threading.Event | None = None,
) -> tuple[str, str]:
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorCancelledError("OpenAI Responses request cancelled")
    base = endpoint.rstrip("/") if endpoint else DEFAULT_OPENAI_COMPAT_URL
    chosen_model = model or "gpt-4o-mini"
    headers: dict[str, str] = {}
    token = api_key.strip() or _api_key_for_openai()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{base}/responses" if base.endswith("/v1") else f"{base}/v1/responses"
    payload: dict[str, Any] = {
        "model": chosen_model,
        "input": prompt,
    }
    post_kwargs: dict[str, Any] = {"timeout_s": timeout_s, "headers": headers}
    if cancel_event is not None:
        post_kwargs["cancel_event"] = cancel_event
    resp = _http_post_json(url, payload, **post_kwargs)
    content = _extract_responses_text(resp)
    if not content:
        raise RuntimeError("OpenAI Responses endpoint returned empty output")
    return content, chosen_model


def _run_anthropic_messages(
    prompt: str,
    *,
    endpoint: str,
    model: str,
    timeout_s: float,
    api_key: str = "",
    cancel_event: threading.Event | None = None,
) -> tuple[str, str]:
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorCancelledError("Anthropic request cancelled")
    base = endpoint.rstrip("/") if endpoint else "https://api.anthropic.com/v1"
    chosen_model = model or "claude-haiku-4-5"
    token = api_key.strip() or _api_key_for_anthropic()
    headers: dict[str, str] = {"anthropic-version": "2023-06-01"}
    if token:
        headers["x-api-key"] = token
        headers["Authorization"] = f"Bearer {token}"
    url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
    payload: dict[str, Any] = {
        "model": chosen_model,
        "max_tokens": 4096,
        "temperature": 0.1,
        "messages": [{"role": "user", "content": prompt}],
    }
    post_kwargs: dict[str, Any] = {"timeout_s": timeout_s, "headers": headers}
    if cancel_event is not None:
        post_kwargs["cancel_event"] = cancel_event
    resp = _http_post_json(url, payload, **post_kwargs)
    blocks = resp.get("content", []) if isinstance(resp, dict) else []
    texts = [
        str(b.get("text", ""))
        for b in blocks
        if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
    ]
    content = "\n".join(texts).strip()
    if not content:
        raise RuntimeError("Anthropic endpoint returned empty content")
    return content, chosen_model


def _run_openai_compat(
    prompt: str,
    *,
    endpoint: str,
    model: str,
    timeout_s: float,
    api_key: str = "",
    cancel_event: threading.Event | None = None,
    allow_responses_fallback: bool = True,
) -> tuple[str, str]:
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorCancelledError("OpenAI-compatible request cancelled")
    base = endpoint.rstrip("/") if endpoint else DEFAULT_OPENAI_COMPAT_URL
    chosen_model = model
    if not chosen_model:
        info = _probe_openai_compat(base, min(3.0, timeout_s), cancel_event, api_key=api_key)
        if cancel_event is not None and cancel_event.is_set():
            raise AdvisorCancelledError("OpenAI-compatible request cancelled")
        chosen_model = info.selected_model or "gpt-4o-mini"
    headers: dict[str, str] = {}
    token = api_key.strip() or _api_key_for_openai()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = (
        f"{base}/chat/completions"
        if base.endswith("/v1")
        else f"{base}/v1/chat/completions"
    )
    payload: dict[str, Any] = {
        "model": chosen_model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": prompt}],
    }
    post_kwargs: dict[str, Any] = {"timeout_s": timeout_s, "headers": headers}
    if cancel_event is not None:
        post_kwargs["cancel_event"] = cancel_event
    try:
        try:
            resp = _http_post_json(url, payload, **post_kwargs)
        except urllib.error.HTTPError as exc:
            if exc.code == 400:
                payload.pop("response_format", None)
                resp = _http_post_json(url, payload, **post_kwargs)
            else:
                raise
        choices = resp.get("choices", []) if isinstance(resp, dict) else []
        if not choices or not isinstance(choices[0], dict):
            raise RuntimeError("OpenAI-compatible endpoint returned no choices")
        msg = choices[0].get("message", {})
        raw_content = msg.get("content", "") if isinstance(msg, dict) else ""
        if isinstance(raw_content, list):
            content = "\n".join(
                str(p.get("text", ""))
                for p in raw_content
                if isinstance(p, dict) and p.get("text")
            )
        else:
            content = str(raw_content or "")
        if not content.strip():
            raise RuntimeError("OpenAI-compatible endpoint returned empty message")
        return content, chosen_model
    except AdvisorCancelledError:
        raise
    except (urllib.error.HTTPError, RuntimeError) as exc:
        if allow_responses_fallback and (
            isinstance(exc, RuntimeError) or exc.code in (400, 404, 422, 501)
        ):
            return _run_openai_responses(
                prompt,
                endpoint=base,
                model=chosen_model,
                timeout_s=timeout_s,
                api_key=token,
                cancel_event=cancel_event,
            )
        raise


def _call_9router_model(
    prompt: str,
    *,
    base: str,
    token: str,
    cand_model: str,
    timeout_s: float,
    cancel_event: threading.Event | None,
) -> tuple[str, str]:
    """Call one model on 9Router, choosing ``/responses`` first for ``cx/`` models."""
    if cand_model.startswith("cx/"):
        try:
            return _run_openai_responses(
                prompt,
                endpoint=base,
                model=cand_model,
                timeout_s=timeout_s,
                api_key=token,
                cancel_event=cancel_event,
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404, 405, 501):
                return _run_openai_compat(
                    prompt,
                    endpoint=base,
                    model=cand_model,
                    timeout_s=timeout_s,
                    api_key=token,
                    cancel_event=cancel_event,
                    allow_responses_fallback=False,
                )
            raise
    return _run_openai_compat(
        prompt,
        endpoint=base,
        model=cand_model,
        timeout_s=timeout_s,
        api_key=token,
        cancel_event=cancel_event,
        allow_responses_fallback=True,
    )


def _run_9router(
    prompt: str,
    *,
    cfg: AdvisorConfig,
    endpoint: str,
    model: str,
    timeout_s: float,
    api_key: str = "",
    cancel_event: threading.Event | None = None,
) -> tuple[str, str]:
    base = endpoint or _resolve_9router_endpoint(cfg)
    token = api_key.strip() or _resolve_9router_token(base)
    if model:
        return _call_9router_model(
            prompt,
            base=base,
            token=token,
            cand_model=model,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
        )

    info = _probe_9router(
        cfg, min(3.5, timeout_s), probe_network=True, cancel_event=cancel_event
    )
    if not info.selected_model:
        raise RuntimeError("9Router has no available models; select a model in Settings")

    # Auto-default failover across up to 3 distinct provider prefixes on transient 429/5xx.
    candidates: list[str] = [info.selected_model]
    seen_prefixes: set[str] = {
        info.selected_model.split("/", 1)[0] if "/" in info.selected_model else info.selected_model
    }
    for cand in info.models:
        if len(candidates) >= 3:
            break
        pfx = cand.split("/", 1)[0] if "/" in cand else cand
        if pfx not in seen_prefixes:
            seen_prefixes.add(pfx)
            candidates.append(cand)

    last_exc: Exception | None = None
    for idx, cand_model in enumerate(candidates):
        if cancel_event is not None and cancel_event.is_set():
            raise AdvisorCancelledError("9Router request cancelled")
        try:
            return _call_9router_model(
                prompt,
                base=base,
                token=token,
                cand_model=cand_model,
                timeout_s=timeout_s,
                cancel_event=cancel_event,
            )
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if idx + 1 < len(candidates) and exc.code in (429, 500, 502, 503, 504):
                _log.warning(
                    "9router auto-default %s returned HTTP %d; trying next provider model %s",
                    cand_model,
                    exc.code,
                    candidates[idx + 1],
                )
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("9Router returned no valid response")


def _run_custom_provider(
    prompt: str,
    *,
    prof: AdvisorProviderProfile,
    model: str,
    timeout_s: float,
    api_key: str = "",
    cancel_event: threading.Event | None = None,
) -> tuple[str, str]:
    token = api_key.strip() or _resolve_profile_token(prof)
    chosen_model = model or prof.default_model or (prof.models[0] if prof.models else "")
    if prof.protocol == "ollama":
        return _run_ollama(
            prompt,
            endpoint=prof.endpoint,
            model=chosen_model,
            timeout_s=timeout_s,
            cancel_event=cancel_event,
        )
    if prof.protocol == "anthropic":
        return _run_anthropic_messages(
            prompt,
            endpoint=prof.endpoint,
            model=chosen_model,
            timeout_s=timeout_s,
            api_key=token,
            cancel_event=cancel_event,
        )
    if prof.protocol == "openai_responses":
        return _run_openai_responses(
            prompt,
            endpoint=prof.endpoint,
            model=chosen_model,
            timeout_s=timeout_s,
            api_key=token,
            cancel_event=cancel_event,
        )
    return _run_openai_compat(
        prompt,
        endpoint=prof.endpoint,
        model=chosen_model,
        timeout_s=timeout_s,
        api_key=token,
        cancel_event=cancel_event,
        allow_responses_fallback=True,
    )


def _find_taskkill() -> str | None:
    """Locate ``taskkill.exe`` even if the user's ``PATH`` is incomplete."""
    found = shutil.which("taskkill")
    if found:
        return found
    sys_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    cand = Path(sys_root) / "System32" / "taskkill.exe"
    return str(cand) if cand.is_file() else None


def _kill_process_tree(pid: int) -> None:
    """Terminate *pid* and all child processes on Windows (prevents .CMD pipe hangs)."""
    if sys.platform != "win32" or pid <= 0:
        return
    taskkill = _find_taskkill()
    if not taskkill:
        return
    with contextlib.suppress(subprocess.SubprocessError, OSError):
        subprocess.run(
            [taskkill, "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=5.0,
            shell=False,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )


def _exec_cli_process(
    argv: list[str],
    prompt: str,
    *,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str, str]:
    """Run an external CLI with ``shell=False``, process-tree timeout, and mid-flight cancel."""
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorCancelledError("CLI analysis cancelled before launch")

    child_env = os.environ.copy()
    child_env["PATH"] = _augmented_search_path()
    child_cwd: str | None = None
    with contextlib.suppress(OSError):
        tmp_dir = str(ensure(local_dir() / "tmp"))
        child_env["TEMP"] = tmp_dir
        child_env["TMP"] = tmp_dir
        advisor_cwd = ensure(local_dir() / "tmp" / "advisor_cwd")
        (advisor_cwd / ".git").mkdir(exist_ok=True)
        child_cwd = str(advisor_cwd)

    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
        cwd=child_cwd,
        env=child_env,
        shell=False,
        creationflags=CREATE_NO_WINDOW,
    )

    kill_lock = threading.Lock()
    finished = False
    was_cancelled = threading.Event()
    watcher: threading.Thread | None = None

    if cancel_event is not None:

        def _watch_cancel() -> None:
            while True:
                if cancel_event.wait(timeout=0.05):
                    with kill_lock:
                        if finished:
                            return
                        was_cancelled.set()
                        if proc.poll() is None:
                            _kill_process_tree(proc.pid)
                            with contextlib.suppress(OSError):
                                proc.kill()
                    return
                with kill_lock:
                    if finished:
                        return

        watcher = threading.Thread(target=_watch_cancel, daemon=True, name="adc-ai-cancel")
        watcher.start()

    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        with kill_lock:
            finished = True
            _kill_process_tree(proc.pid)
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.communicate(timeout=2.0)
        if was_cancelled.is_set() or (cancel_event is not None and cancel_event.is_set()):
            raise AdvisorCancelledError("CLI analysis cancelled") from exc
        raise TimeoutError(f"CLI timed out after {timeout_s:.1f}s") from exc
    except OSError as exc:
        if was_cancelled.is_set() or (cancel_event is not None and cancel_event.is_set()):
            raise AdvisorCancelledError("CLI analysis cancelled") from exc
        raise
    finally:
        with kill_lock:
            finished = True
        if watcher is not None:
            watcher.join(timeout=1.0)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError, ValueError):
                    pipe.close()

    if was_cancelled.is_set() or (cancel_event is not None and cancel_event.is_set()):
        raise AdvisorCancelledError("CLI analysis cancelled")
    return int(proc.returncode or 0), stdout or "", stderr or ""


def _write_temp_prompt_file(prompt: str) -> str:
    """Write *prompt* into a UTF-8 temp file under ``local_dir()/tmp`` (Zero-Disk-C safe)."""
    tmp_root = ensure(local_dir() / "tmp")
    fd, path = tempfile.mkstemp(prefix="adc_prompt_", suffix=".txt", dir=str(tmp_root))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
    except Exception:
        with contextlib.suppress(OSError):
            Path(path).unlink(missing_ok=True)
        raise
    return path


def _run_agent_cli(
    backend_id: str,
    prompt: str,
    *,
    model: str,
    timeout_s: float,
    custom_cli: str = "",
    cancel_event: threading.Event | None = None,
) -> tuple[str, str]:
    if cancel_event is not None and cancel_event.is_set():
        raise AdvisorCancelledError(f"{backend_id} cancelled")

    search_path = _augmented_search_path()
    tmp_prompt_path: str | None = None
    stdin_payload = prompt

    try:
        if backend_id == "custom_cli":
            custom_exe = _clean_custom_cli(custom_cli)
            if not custom_exe:
                raise RuntimeError("custom Agent CLI path is not configured or does not exist")
            argv = [custom_exe]
            model_label = model or os.path.basename(custom_exe)
        else:
            spec = _AGENT_SPEC_MAP.get(backend_id)
            if spec is None:
                raise RuntimeError(f"unsupported CLI backend: {backend_id}")
            exe = _locate_agent_binary(spec, search_path)
            if not exe:
                raise RuntimeError(f"{spec.label_en} CLI is not installed on this machine")
            model_label = model or spec.default_model_label

            if backend_id == "agy":
                chosen_model = model or "gemini-4-hydrogen-low"
                argv = [exe, "--disable-slash-commands", "--model", chosen_model]
                model_label = chosen_model
            elif backend_id == "claude":
                argv = [
                    exe,
                    "--print",
                    "--no-session-persistence",
                    "--tools",
                    "",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                    "--setting-sources",
                    "user",
                    "--effort",
                    "low",
                    "--system-prompt",
                    "Respond with STRICT RAW JSON ONLY.",
                    "--output-format",
                    "text",
                ]
                if model:
                    argv.extend(["--model", model])
            elif backend_id == "codex":
                argv = [
                    exe,
                    "exec",
                    "--ephemeral",
                    "--sandbox",
                    "read-only",
                    "--skip-git-repo-check",
                    "-c",
                    'model_reasoning_effort="low"',
                ]
                if model:
                    argv.extend(["-m", model])
                argv.append("-")
            elif backend_id == "copilot":
                argv = [
                    exe,
                    "-s",
                    "--no-ask-user",
                    "--no-auto-update",
                    "--no-custom-instructions",
                    "--disable-builtin-mcps",
                    "--available-tools",
                    "none",
                ]
                if model:
                    argv.extend(["--model", model])
                argv.extend(
                    [
                        "-p",
                        "Analyze the AI brain artifacts JSON from stdin "
                        "and reply with raw JSON only.",
                    ]
                )
            elif backend_id == "kiro":
                argv = [
                    exe,
                    "chat",
                    "--no-interactive",
                    "--trust-tools=",
                    "--wrap",
                    "never",
                ]
                if model:
                    argv.extend(["--model", model])
            elif backend_id == "qoder":
                argv = [
                    exe,
                    "--print",
                    "--no-session-persistence",
                    "--tools",
                    "",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                ]
                if model:
                    argv.extend(["-m", model])
            elif backend_id == "grok":
                tmp_prompt_path = _write_temp_prompt_file(prompt)
                stdin_payload = ""
                argv = [
                    exe,
                    "--no-memory",
                    "--no-plan",
                    "--no-subagents",
                    "--disable-web-search",
                    "--tools",
                    "",
                    "--prompt-file",
                    tmp_prompt_path,
                ]
                if model:
                    argv.extend(["-m", model])
            elif backend_id in ("gemini", "qwen"):
                argv = [exe, "-p", ""]
                if model:
                    argv.extend(["-m", model])
            elif backend_id == "opencode":
                argv = [exe, "run"]
                if model:
                    argv.extend(["-m", model])
            elif backend_id == "cursor_agent":
                argv = [exe, "-p", "--output-format", "text"]
                if model:
                    argv.extend(["--model", model])
            elif backend_id == "aider":
                tmp_prompt_path = _write_temp_prompt_file(prompt)
                stdin_payload = ""
                argv = [
                    exe,
                    "--no-git",
                    "--no-auto-commits",
                    "--yes-always",
                    "--message-file",
                    tmp_prompt_path,
                ]
                if model:
                    argv.extend(["--model", model])
            elif backend_id == "goose":
                tmp_prompt_path = _write_temp_prompt_file(prompt)
                stdin_payload = ""
                argv = [exe, "run", "--no-session", "-i", tmp_prompt_path]
            else:
                raise RuntimeError(f"unsupported CLI backend: {backend_id}")

        if cancel_event is not None:
            rc, stdout, stderr = _exec_cli_process(
                argv, stdin_payload, timeout_s=timeout_s, cancel_event=cancel_event
            )
        else:
            rc, stdout, stderr = _exec_cli_process(argv, stdin_payload, timeout_s=timeout_s)
    finally:
        if tmp_prompt_path is not None:
            with contextlib.suppress(OSError):
                Path(tmp_prompt_path).unlink(missing_ok=True)

    if rc != 0:
        err_tail = (stderr or stdout).strip()[-240:]
        raise RuntimeError(f"{backend_id} exited {rc}: {err_tail}")
    output = stdout.strip()
    if not output:
        raise RuntimeError(f"{backend_id} produced empty output")
    return output, model_label


# ---------------------------------------------------------------------------
# Public Entrypoint: advise_artifacts
# ---------------------------------------------------------------------------


def _cancelled_run(req_backend: str, t0: float) -> AdvisorRunResult:
    _log.info(
        "ai_advisor: cancelled requested=%s elapsed=%.2fs",
        req_backend,
        time.monotonic() - t0,
    )
    return AdvisorRunResult(
        backend_requested=req_backend,
        backend_used="cancelled",
        backend_label_vi="Đã dừng",
        backend_label_en="Cancelled",
        model_used="",
        elapsed_s=time.monotonic() - t0,
        cancelled=True,
        verdicts={},
    )


def advise_artifacts(
    artifacts: Sequence[AgentArtifact],
    *,
    config: AdvisorConfig | None = None,
    backend_override: str | None = None,
    model_override: str | None = None,
    endpoint_override: str | None = None,
    api_key: str = "",
    cancel_event: threading.Event | None = None,
) -> AdvisorRunResult:
    """Inspect *artifacts* using strictly the user-selected installed AI Agent + safety guards."""
    t0 = time.monotonic()
    cfg = config or load_advisor_config()
    endpoint = _clean_endpoint(endpoint_override) if endpoint_override is not None else cfg.endpoint
    batch = list(artifacts)[: cfg.max_batch]

    if isinstance(backend_override, str) and backend_override.strip():
        chosen = _normalize_backend_id(backend_override)
        if not chosen:
            raw_id = backend_override.strip()
            raise AdvisorBackendError(
                "advisor_failed",
                raw_id,
                raw_id,
                raw_id,
                f"Unsupported or removed backend '{raw_id}'. Select an installed AI Agent.",
            )
    else:
        chosen = cfg.backend

    if cancel_event is not None and cancel_event.is_set():
        return _cancelled_run(chosen or "none", t0)

    if not chosen:
        probe_cfg = AdvisorConfig(
            backend="",
            model=cfg.model,
            endpoint=endpoint,
            custom_cli=cfg.custom_cli,
            timeout_s=cfg.timeout_s,
            max_batch=cfg.max_batch,
            backend_models=cfg.backend_models,
            providers=cfg.providers,
        )
        try:
            if cancel_event is not None:
                probed = discover_backends(
                    probe_cfg, probe_network=True, cancel_event=cancel_event
                )
            else:
                probed = discover_backends(probe_cfg, probe_network=True)
        except AdvisorCancelledError:
            return _cancelled_run("none", t0)
        chosen = resolve_selected_backend(probe_cfg, probed)

    if not chosen:
        raise AdvisorBackendError(
            "no_agent_installed",
            "none",
            "Chưa có Agent",
            "No installed Agent",
            "No installed AI Agent CLI or configured local LLM was detected on this machine.",
        )

    model = (
        _clean_model(model_override)
        if model_override is not None and model_override.strip()
        else cfg.model_for(chosen)
    )
    label_vi, label_en = _backend_labels(chosen, cfg.custom_cli, cfg.providers)

    if not batch:
        return AdvisorRunResult(
            backend_requested=chosen,
            backend_used=chosen,
            backend_label_vi=label_vi,
            backend_label_en=label_en,
            model_used="",
            elapsed_s=time.monotonic() - t0,
            verdicts={},
        )

    # Extract read-only redacted evidence dossiers concurrently.
    def _extract_checked(art: AgentArtifact) -> ArtifactEvidence | None:
        if cancel_event is not None and cancel_event.is_set():
            return None
        return extract_artifact_evidence(art)

    if len(batch) <= 2:
        raw_evs = [_extract_checked(art) for art in batch]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(batch)), thread_name_prefix="adc-ev") as ex:
            raw_evs = list(ex.map(_extract_checked, batch))

    if cancel_event is not None and cancel_event.is_set():
        return _cancelled_run(chosen, t0)

    ev_list = [ev for ev in raw_evs if ev is not None]
    ev_map = {ev.node_id: ev for ev in ev_list}
    prompt = _build_advisor_prompt(ev_list)
    ollama_ep, openai_ep = _route_endpoints(
        AdvisorConfig(backend=chosen, endpoint=endpoint)
    )

    try:
        prof = cfg.provider_by_id(chosen)
        if chosen == "9router":
            raw_out, used_model = _run_9router(
                prompt,
                cfg=cfg,
                endpoint=endpoint if (endpoint_override or cfg.backend == "9router") else "",
                model=model,
                timeout_s=cfg.timeout_s,
                api_key=api_key,
                cancel_event=cancel_event,
            )
        elif prof is not None:
            raw_out, used_model = _run_custom_provider(
                prompt,
                prof=prof,
                model=model,
                timeout_s=cfg.timeout_s,
                api_key=api_key,
                cancel_event=cancel_event,
            )
        elif chosen == "lmstudio":
            raw_out, used_model = _run_openai_compat(
                prompt,
                endpoint=endpoint or DEFAULT_LMSTUDIO_URL,
                model=model,
                timeout_s=cfg.timeout_s,
                api_key=api_key,
                cancel_event=cancel_event,
            )
        elif chosen == "anthropic_compat":
            raw_out, used_model = _run_anthropic_messages(
                prompt,
                endpoint=endpoint or "https://api.anthropic.com/v1",
                model=model,
                timeout_s=cfg.timeout_s,
                api_key=api_key,
                cancel_event=cancel_event,
            )
        elif chosen == "ollama":
            if cancel_event is not None:
                raw_out, used_model = _run_ollama(
                    prompt,
                    endpoint=ollama_ep,
                    model=model,
                    timeout_s=cfg.timeout_s,
                    cancel_event=cancel_event,
                )
            else:
                raw_out, used_model = _run_ollama(
                    prompt, endpoint=ollama_ep, model=model, timeout_s=cfg.timeout_s
                )
        elif chosen == "openai_compat":
            if cancel_event is not None:
                raw_out, used_model = _run_openai_compat(
                    prompt,
                    endpoint=openai_ep,
                    model=model,
                    timeout_s=cfg.timeout_s,
                    api_key=api_key,
                    cancel_event=cancel_event,
                )
            else:
                raw_out, used_model = _run_openai_compat(
                    prompt,
                    endpoint=openai_ep,
                    model=model,
                    timeout_s=cfg.timeout_s,
                    api_key=api_key,
                )
        elif chosen in _AGENT_SPEC_MAP or chosen == "custom_cli":
            cli_kw: dict[str, Any] = {
                "model": model,
                "timeout_s": cfg.timeout_s,
            }
            if chosen == "custom_cli":
                cli_kw["custom_cli"] = cfg.custom_cli
            if cancel_event is not None:
                cli_kw["cancel_event"] = cancel_event
            raw_out, used_model = _run_agent_cli(chosen, prompt, **cli_kw)
        else:
            raise RuntimeError(f"unknown backend: {chosen}")

        if cancel_event is not None and cancel_event.is_set():
            return _cancelled_run(chosen, t0)

        verdicts = _parse_verdicts_from_json(
            raw_out,
            ev_map,
            backend_used=chosen,
            model_used=used_model,
        )
    except AdvisorCancelledError:
        return _cancelled_run(chosen, t0)
    except AdvisorBackendError:
        raise
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            return _cancelled_run(chosen, t0)
        detail = " ".join(str(exc).split())[:260] or type(exc).__name__
        _log.warning("ai_advisor backend %s failed: %s", chosen, detail)
        raise AdvisorBackendError("advisor_failed", chosen, label_vi, label_en, detail) from exc

    _log.info(
        "ai_advisor: backend=%s model=%s analyzed=%d elapsed=%.2fs",
        chosen,
        used_model,
        len(verdicts),
        time.monotonic() - t0,
    )
    return AdvisorRunResult(
        backend_requested=chosen,
        backend_used=chosen,
        backend_label_vi=label_vi,
        backend_label_en=label_en,
        model_used=used_model,
        elapsed_s=time.monotonic() - t0,
        verdicts=verdicts,
    )
