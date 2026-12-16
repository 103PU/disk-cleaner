r"""The 49 targets, declared rather than coded (docs/02-SPEC.md 5).

This module is data. Each row names a **resolver** -- how to find the real paths
on *this* machine -- and a **strategy** -- how to clean them. Neither is invented
here and no row contains an ``if``. v1 mixed the path, the measurement, the risk
label and the delete into one function per target (``src/cleaner_backend.py``),
which made a wrong path and a wrong risk tier the same kind of edit and made
neither testable without deleting something.

Three rules hold across the whole table:

* **A missing tool or a missing directory is not a target.** Availability is the
  resolver's answer, and a resolver reports ``unavailable`` with a reason instead
  of guessing (BUG-02, BUG-03). Several rows resolve to nothing on this machine;
  that is the correct answer, not a hole in the catalogue.
* **The risk tier is SPEC 4.3's definition, not v1's optimism.** ``windows_logs``
  is CAUTION (BUG-08), the nuget rows are split so the 2.21 GB half is
  REBUILDABLE, and everything irreversible or system-configuration-changing is
  DANGEROUS and outside every preset (BUG-09).
* **Recycle unless recycling would be pointless.** SPEC 4.5 makes
  ``RecycleDelete`` the default for the user profile because it is the only undo
  ADC can offer. It is not used where the bytes are pure machine-regenerable
  cache measured in gigabytes: moving 4.96 GB of Chrome cache into the Recycle
  Bin frees nothing until the bin is emptied, and the bin is then holding data
  nobody would ever restore.

Two decisions the SPEC left open, made here and worth knowing:

* **Presets.** No SPEC table defines them. ``safe`` is SAFE only; ``deep`` adds
  REBUILDABLE and CAUTION and **never** DANGEROUS. Scheduled runs (SPEC 6.5) are
  narrower still: SAFE, and nothing that needs its own screen.
* **``chrome_ai_weights`` is REBUILDABLE, not SAFE.** SPEC 5 labels it SAFE while
  SPEC 4.3 defines REBUILDABLE as exactly this case -- rebuilding costs bandwidth
  (~4 GB re-download). The tier definition wins, which means the row is not
  ticked by default and shows its rebuild cost.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Final

from .resolvers import (
    AnyOf,
    ChromiumProfiles,
    GlobPath,
    RecycleBins,
    Resolution,
    Resolver,
    StaticPath,
    Systemic,
    ToolPresence,
    ToolQuery,
)
from .strategies import (
    Advise,
    AgySessionDelete,
    HardDelete,
    RecycleDelete,
    Strategy,
    ToolCommand,
    WinNative,
)


class Category(str, Enum):
    """The UI's grouping. ``str`` so it serialises across the bridge as itself."""

    DEV = "dev"
    BROWSER = "browser"
    IDE = "ide"
    AI_ML = "ai_ml"
    SYSTEM = "system"
    TEMP = "temp"
    VM = "vm"
    APP = "app"


class Risk(str, Enum):
    """SPEC 4.3. The order is the order the UI presents them in."""

    SAFE = "safe"
    REBUILDABLE = "rebuildable"
    CAUTION = "caution"
    DANGEROUS = "dangerous"


@dataclass(frozen=True)
class Target:
    """One catalogue row (SPEC 4.2).

    ``admin_required`` is declared per row rather than derived from the strategy:
    ``WinNative`` needs administrator for two of its three operations and not for
    emptying the Recycle Bin, so the strategy class cannot answer for the row.
    ``tests/test_targets.py`` checks the two never disagree.

    The ``_en`` halves of ``est_note`` and ``rebuild_cost`` are an addition to
    SPEC 4.2, which lists only ``_vi``. Every other user-visible string in the
    dataclass is a pair, and a warning that stays Vietnamese in the English UI is
    a defect P4 would have to come back and fix.
    """

    id: str
    name_vi: str
    name_en: str
    desc_vi: str
    desc_en: str
    category: Category
    risk: Risk
    resolver: Resolver
    strategy: Strategy
    admin_required: bool = False
    min_age_hours: int = 0
    est_note_vi: str | None = None
    est_note_en: str | None = None
    rebuild_cost_vi: str | None = None
    rebuild_cost_en: str | None = None
    # Not a checkbox: it gets its own screen because the operation needs
    # prechecks or separate actions (``vss_manage``, ``docker_vhdx_compact``).
    standalone: bool = False

    def resolve(self) -> Resolution:
        """Ask the resolver. Never raises; an absent target answers unavailable."""
        return self.resolver.resolve()

    @property
    def reversible(self) -> bool:
        return self.strategy.reversible

    def as_dict(self) -> dict[str, Any]:
        """What the bridge sends the UI. No paths: those come from a resolve."""
        return {
            "id": self.id,
            "name": {"vi": self.name_vi, "en": self.name_en},
            "desc": {"vi": self.desc_vi, "en": self.desc_en},
            "category": self.category.value,
            "risk": self.risk.value,
            "resolver": self.resolver.kind,
            "strategy": self.strategy.kind,
            "reversible": self.reversible,
            "admin_required": self.admin_required,
            "min_age_hours": self.min_age_hours,
            "est_note": {"vi": self.est_note_vi, "en": self.est_note_en},
            "rebuild_cost": {"vi": self.rebuild_cost_vi, "en": self.rebuild_cost_en},
            "standalone": self.standalone,
        }


# ---------------------------------------------------------------------------
# DEV -- package manager caches (SPEC 5, "DEV")
#
# Four of these are ToolCommand rather than a raw delete, and that is the whole
# reason the section exists twice over: uv hardlinks its cache into live venvs,
# so deleting the files frees nothing until the last link goes (BUG-07), and
# npm/pnpm keep an index that a raw delete leaves lying about its contents.
# ---------------------------------------------------------------------------
_DEV: Final[tuple[Target, ...]] = (
    Target(
        id="uv_cache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache uv (Python)", name_en="uv cache (Python)",
        desc_vi="Wheel và kho cache uv đã tải; dọn bằng lệnh uv cache clean.",
        desc_en="uv's downloaded wheels and archives; cleared cleanly via uv cache clean.",
        resolver=ToolQuery(("uv", "cache", "dir")),
        strategy=ToolCommand(("uv", "cache", "clean", "--force"), ok_codes=(0, 1, 2)),
        est_note_vi=(
            "venv hardlink cùng ổ vẫn an toàn; "
            "dung lượng trống tăng ngay với gói không còn liên kết."
        ),
        est_note_en=(
            "Same-volume hardlinked venvs stay intact; "
            "unlinked cache space frees immediately."
        ),
        rebuild_cost_vi="Lần cài kế tiếp tải lại ~1.8 GB.",
        rebuild_cost_en="The next install re-downloads ~1.8 GB.",
    ),
    Target(
        id="npm_cache", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Cache npm (_cacache)", name_en="npm cache (_cacache)",
        desc_vi="Gói npm đã tải (_cacache). npm tự tải lại khi cần.",
        desc_en="npm's _cacache of downloaded packages; refetched on demand.",
        resolver=ToolQuery(("npm", "config", "get", "cache"), subpath="_cacache"),
        strategy=ToolCommand(("npm", "cache", "clean", "--force")),
    ),
    Target(
        id="npm_npx_cache", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Cache gói tạm npx (_npx)", name_en="npx ephemeral package cache (_npx)",
        desc_vi="Môi trường gói tạm do npx tải về trong npm-cache; tự cài lại khi gọi npx.",
        desc_en="Ephemeral package environments downloaded by npx; reinstalled on demand.",
        resolver=ToolQuery(("npm", "config", "get", "cache"), subpath="_npx"),
        strategy=HardDelete(),
    ),
    Target(
        id="pnpm_store", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Store pnpm", name_en="pnpm store",
        desc_vi="Store thật do pnpm khai báo, có thể nằm ở ổ khác.",
        desc_en="The store pnpm itself reports, which can be on another volume.",
        resolver=ToolQuery(("pnpm", "store", "path")),
        strategy=ToolCommand(("pnpm", "store", "prune")),
        est_note_vi="v1 đoán %LOCALAPPDATA%\\pnpm nên báo 0 B (BUG-02).",
        est_note_en="v1 guessed %LOCALAPPDATA%\\pnpm and reported 0 B (BUG-02).",
    ),
    Target(
        id="pip_cache", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Cache pip", name_en="pip cache",
        desc_vi="Wheel pip đã build và tải về.",
        desc_en="Wheels pip has built or downloaded.",
        resolver=ToolQuery(("pip", "cache", "dir")),
        strategy=ToolCommand(("pip", "cache", "purge")),
    ),
    Target(
        id="nuget_http", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Cache HTTP NuGet", name_en="NuGet HTTP cache",
        desc_vi="Phản hồi HTTP đã cache của NuGet, tách khỏi gói global.",
        desc_en="NuGet's cached HTTP responses, kept apart from global-packages.",
        resolver=StaticPath(r"%LOCALAPPDATA%\NuGet\v3-cache"),
        strategy=ToolCommand(("dotnet", "nuget", "locals", "http-cache", "--clear")),
    ),
    Target(
        id="nuget_global", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Gói NuGet global", name_en="NuGet global packages",
        desc_vi="Gói đã giải nén dùng chung cho mọi project .NET.",
        desc_en="Extracted packages shared by every .NET project on the machine.",
        resolver=StaticPath(r"~\.nuget\packages"),
        strategy=ToolCommand(("dotnet", "nuget", "locals", "global-packages", "--clear")),
        rebuild_cost_vi="Build .NET kế tiếp restore lại ~2.2 GB.",
        rebuild_cost_en="The next .NET build restores ~2.2 GB.",
    ),
    Target(
        id="yarn_cache", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Cache Yarn", name_en="Yarn cache",
        desc_vi="Gói Yarn đã tải. Không có trên máy này.",
        desc_en="Yarn's downloaded packages. Not present on this machine.",
        resolver=StaticPath(r"%LOCALAPPDATA%\Yarn\Cache"),
        strategy=HardDelete(),
    ),
    Target(
        id="cargo_registry", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Registry Cargo (Rust)", name_en="Cargo registry (Rust)",
        desc_vi="Crate đã tải và giải nén. Giữ nguyên thư mục bin và .crates.",
        desc_en="Downloaded and unpacked crates; bin/ and .crates are left alone.",
        resolver=AnyOf((
            StaticPath(r"~\.cargo\registry\cache"),
            StaticPath(r"~\.cargo\registry\src"),
        )),
        strategy=HardDelete(),
        rebuild_cost_vi="cargo build kế tiếp tải lại crate.",
        rebuild_cost_en="The next cargo build re-downloads the crates.",
    ),
    Target(
        id="go_modcache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache module Go", name_en="Go module cache",
        desc_vi="Module Go đã tải. Xoá qua go clean vì file để read-only.",
        desc_en="Downloaded Go modules; cleaned via go clean, as they are read-only.",
        resolver=ToolQuery(("go", "env", "GOMODCACHE")),
        strategy=ToolCommand(("go", "clean", "-modcache")),
        rebuild_cost_vi="go build kế tiếp tải lại module.",
        rebuild_cost_en="The next go build re-downloads the modules.",
    ),
    Target(
        id="gradle_caches", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache Gradle", name_en="Gradle caches",
        desc_vi="Dependency và build cache của Gradle.",
        desc_en="Gradle's dependency and build caches.",
        resolver=StaticPath(r"~\.gradle\caches"),
        strategy=HardDelete(),
        rebuild_cost_vi="Build Gradle kế tiếp tải lại dependency.",
        rebuild_cost_en="The next Gradle build re-resolves its dependencies.",
    ),
    Target(
        id="maven_repo", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Repository Maven", name_en="Maven repository",
        desc_vi="Artifact Maven đã tải về ~\\.m2.",
        desc_en="Artifacts Maven has downloaded into ~\\.m2.",
        resolver=StaticPath(r"~\.m2\repository"),
        strategy=HardDelete(),
        rebuild_cost_vi="Build Maven kế tiếp tải lại artifact.",
        rebuild_cost_en="The next Maven build re-downloads the artifacts.",
    ),
    Target(
        id="go_build_cache", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Cache build Go (GOCACHE)", name_en="Go build cache (GOCACHE)",
        desc_vi="Object biên dịch trung gian của Go, tự dựng lại khi build.",
        desc_en="Intermediate Go compiler artifacts; automatically rebuilt on build.",
        resolver=ToolQuery(("go", "env", "GOCACHE")),
        strategy=ToolCommand(("go", "clean", "-cache")),
    ),
    Target(
        id="bun_cache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache gói Bun", name_en="Bun package cache",
        desc_vi="Gói JS/TS đã tải trong kho cài đặt toàn cục của Bun.",
        desc_en="Downloaded JS/TS packages in Bun's global install cache.",
        resolver=StaticPath(r"~\.bun\install\cache"),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần bun install kế tiếp sẽ tải lại gói.",
        rebuild_cost_en="The next bun install re-downloads packages.",
    ),
    Target(
        id="deno_cache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache Deno", name_en="Deno cache",
        desc_vi="Module, npm và bytecode biên dịch đã tải của Deno.",
        desc_en="Deno's cached modules, npm registry downloads and compiled files.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\deno\deps"),
            StaticPath(r"%LOCALAPPDATA%\deno\npm"),
            StaticPath(r"%LOCALAPPDATA%\deno\gen"),
        )),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần chạy Deno kế tiếp sẽ tải và biên dịch lại dependency.",
        rebuild_cost_en="The next Deno run re-fetches and recompiles dependencies.",
    ),
    Target(
        id="poetry_cache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache Poetry (Python)", name_en="Poetry cache (Python)",
        desc_vi="Artifact và cache gói Poetry; giữ nguyên thư mục virtualenvs.",
        desc_en="Poetry package artifacts and cache; virtualenvs are left untouched.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\pypoetry\Cache\artifacts"),
            StaticPath(r"%LOCALAPPDATA%\pypoetry\Cache\cache"),
        )),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần poetry install kế tiếp tải lại wheel.",
        rebuild_cost_en="The next poetry install re-downloads wheels.",
    ),
    Target(
        id="composer_cache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache Composer (PHP)", name_en="Composer cache (PHP)",
        desc_vi="Gói zip và metadata repo đã tải của PHP Composer.",
        desc_en="Downloaded package archives and repo metadata for PHP Composer.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\Composer\files"),
            StaticPath(r"%LOCALAPPDATA%\Composer\repo"),
        )),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần composer install kế tiếp tải lại gói PHP.",
        rebuild_cost_en="The next composer install re-downloads PHP packages.",
    ),
    Target(
        id="chocolatey_cache", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Cache tải về Chocolatey", name_en="Chocolatey download cache",
        desc_vi="File cài đặt HTTP tạm do Chocolatey giữ lại sau khi cài gói.",
        desc_en="Temporary HTTP installer downloads kept by Chocolatey after install.",
        resolver=AnyOf((
            StaticPath(r"%PROGRAMDATA%\ChocolateyHttpCache"),
            StaticPath(r"%PROGRAMDATA%\chocolatey\cache"),
            StaticPath(r"%LOCALAPPDATA%\Temp\chocolatey"),
        )),
        strategy=HardDelete(),
        admin_required=True,
    ),
    Target(
        id="electron_builder_cache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache Electron & node-gyp", name_en="Electron & node-gyp caches",
        desc_vi="Binary runtime Electron, công cụ đóng gói và header C++ node-gyp.",
        desc_en="Cached Electron binaries, electron-builder tools and node-gyp headers.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\electron\Cache"),
            StaticPath(r"%LOCALAPPDATA%\electron-builder\Cache"),
            StaticPath(r"%LOCALAPPDATA%\node-gyp\Cache"),
        )),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần build app Electron/native kế tiếp tải lại binary.",
        rebuild_cost_en="The next Electron or native module build re-downloads binaries.",
    ),
    Target(
        id="dart_pub_cache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache Dart / Flutter Pub", name_en="Dart / Flutter Pub cache",
        desc_vi="Gói Pub đã tải và cache máy chủ Dart; giữ nguyên bin và global_packages.",
        desc_en="Downloaded Pub packages and Dart server cache; keeps bin/ and global_packages.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\Pub\Cache\hosted"),
            StaticPath(r"%LOCALAPPDATA%\Pub\Cache\hosted-hashes"),
            StaticPath(r"%LOCALAPPDATA%\Pub\Cache\git\cache"),
            StaticPath(r"%LOCALAPPDATA%\Pub\Cache\_temp"),
            StaticPath(r"%LOCALAPPDATA%\.dartServer"),
        )),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần flutter/dart pub get kế tiếp tải lại gói.",
        rebuild_cost_en="The next flutter/dart pub get re-downloads packages.",
    ),
    Target(
        id="typescript_cache", category=Category.DEV, risk=Risk.REBUILDABLE,
        name_vi="Cache TypeScript ATA", name_en="TypeScript ATA cache",
        desc_vi="Cache tự động tải kiểu @types của máy chủ ngôn ngữ TypeScript.",
        desc_en="Automatic Type Acquisition (@types) cache of the TypeScript language server.",
        resolver=StaticPath(r"%LOCALAPPDATA%\Microsoft\TypeScript"),
        strategy=HardDelete(),
        rebuild_cost_vi="IDE tự tải lại @types khi mở dự án JS/TS.",
        rebuild_cost_en="IDE automatically re-fetches @types when opening JS/TS projects.",
    ),
    Target(
        id="puccinialin_cache", category=Category.DEV, risk=Risk.SAFE,
        name_vi="Cache bootstrap Rust / Maturin (puccinialin)",
        name_en="Rust / Maturin bootstrap cache (puccinialin)",
        desc_vi="Bộ cài toolchain Rust tạm thời do maturin và puccinialin tải về khi build wheel.",
        desc_en="Temporary Rust toolchain archives cached by maturin and puccinialin.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\puccinialin\puccinialin\Cache"),
            StaticPath(r"%LOCALAPPDATA%\puccinialin\cache"),
        )),
        strategy=HardDelete(),
    ),
)

# ---------------------------------------------------------------------------
# BROWSER -- multiplied by profile (SPEC 5, "BROWSER")
#
# The v1 number for Chrome was a fraction of the real one because it looked at
# ``Default`` alone; there are nine profiles here. HardDelete, not Recycle: these
# are gigabytes of pure cache, and the Recycle Bin would hold every byte of it
# without freeing any space until it is emptied.
# ---------------------------------------------------------------------------
_BROWSER: Final[tuple[Target, ...]] = (
    Target(
        id="chrome_caches", category=Category.BROWSER, risk=Risk.SAFE,
        name_vi="Cache Chrome (mọi profile)", name_en="Chrome caches (all profiles)",
        desc_vi="Cache HTTP, code, GPU và Service Worker của từng profile.",
        desc_en="HTTP, code, GPU and Service Worker caches of every profile.",
        resolver=ChromiumProfiles(r"%LOCALAPPDATA%\Google\Chrome\User Data"),
        strategy=HardDelete(),
        est_note_vi="Đóng Chrome trước khi dọn, nếu không nhiều file bị khoá.",
        est_note_en="Close Chrome first, or many files will be locked.",
    ),
    Target(
        id="edge_caches", category=Category.BROWSER, risk=Risk.SAFE,
        name_vi="Cache Edge (mọi profile)", name_en="Edge caches (all profiles)",
        desc_vi="Cùng bộ cache như Chrome, cho từng profile Edge.",
        desc_en="The same cache set as Chrome, per Edge profile.",
        resolver=ChromiumProfiles(r"%LOCALAPPDATA%\Microsoft\Edge\User Data"),
        strategy=HardDelete(),
        est_note_vi="WebView2 dùng chung runtime với Edge; đóng Edge trước.",
        est_note_en="WebView2 shares the Edge runtime; close Edge first.",
    ),
    Target(
        id="chrome_ai_weights", category=Category.BROWSER, risk=Risk.REBUILDABLE,
        name_vi="Model AI on-device của Chrome", name_en="Chrome on-device AI model",
        desc_vi="Trọng số model Chrome tải để chạy AI ngay trên máy.",
        desc_en="Model weights Chrome downloads to run AI locally.",
        resolver=StaticPath(r"%LOCALAPPDATA%\Google\Chrome\User Data\OptGuideOnDeviceModel"),
        strategy=HardDelete(),
        est_note_vi="Chrome sẽ tải lại nếu tính năng AI vẫn bật.",
        est_note_en="Chrome downloads it again while the AI feature stays on.",
        rebuild_cost_vi="Tải lại ~4 GB.",
        rebuild_cost_en="Re-downloads ~4 GB.",
    ),
    Target(
        id="firefox_caches", category=Category.BROWSER, risk=Risk.SAFE,
        name_vi="Cache Firefox (mọi profile)", name_en="Firefox caches (all profiles)",
        desc_vi="Cache đĩa, khởi động và jump list của mọi profile Firefox.",
        desc_en="Disk, startup and jump-list caches across all Firefox profiles.",
        resolver=AnyOf((
            GlobPath(r"%LOCALAPPDATA%\Mozilla\Firefox\Profiles\*\cache2", dirs_only=True),
            GlobPath(r"%LOCALAPPDATA%\Mozilla\Firefox\Profiles\*\startupCache", dirs_only=True),
            GlobPath(r"%LOCALAPPDATA%\Mozilla\Firefox\Profiles\*\jumpListCache", dirs_only=True),
        )),
        strategy=HardDelete(),
        est_note_vi="Đóng Firefox trước khi dọn để tránh file bị khoá.",
        est_note_en="Close Firefox first to avoid locked cache files.",
    ),
    Target(
        id="brave_caches", category=Category.BROWSER, risk=Risk.SAFE,
        name_vi="Cache Brave (mọi profile)", name_en="Brave caches (all profiles)",
        desc_vi="Cache HTTP, code, GPU và Service Worker của từng profile Brave.",
        desc_en="HTTP, code, GPU and Service Worker caches of every Brave profile.",
        resolver=ChromiumProfiles(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data"),
        strategy=HardDelete(),
        est_note_vi="Đóng Brave trước khi dọn để giải phóng tối đa.",
        est_note_en="Close Brave first for maximum reclaim.",
    ),
    Target(
        id="opera_caches", category=Category.BROWSER, risk=Risk.SAFE,
        name_vi="Cache Opera / Opera GX", name_en="Opera / Opera GX caches",
        desc_vi="Cache HTTP, code, GPU và Service Worker của Opera Stable và Opera GX.",
        desc_en="HTTP, code, GPU and Service Worker caches of Opera Stable and Opera GX.",
        resolver=AnyOf((
            ChromiumProfiles(r"%LOCALAPPDATA%\Opera Software\Opera Stable"),
            ChromiumProfiles(r"%LOCALAPPDATA%\Opera Software\Opera GX Stable"),
            StaticPath(r"%LOCALAPPDATA%\Opera Software\Opera Stable\Cache"),
            StaticPath(r"%LOCALAPPDATA%\Opera Software\Opera Stable\Code Cache"),
            StaticPath(r"%LOCALAPPDATA%\Opera Software\Opera Stable\GPUCache"),
            StaticPath(r"%LOCALAPPDATA%\Opera Software\Opera GX Stable\Cache"),
            StaticPath(r"%LOCALAPPDATA%\Opera Software\Opera GX Stable\Code Cache"),
            StaticPath(r"%LOCALAPPDATA%\Opera Software\Opera GX Stable\GPUCache"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="vivaldi_caches", category=Category.BROWSER, risk=Risk.SAFE,
        name_vi="Cache Vivaldi (mọi profile)", name_en="Vivaldi caches (all profiles)",
        desc_vi="Cache HTTP, code, GPU và Service Worker của từng profile Vivaldi.",
        desc_en="HTTP, code, GPU and Service Worker caches of every Vivaldi profile.",
        resolver=ChromiumProfiles(r"%LOCALAPPDATA%\Vivaldi\User Data"),
        strategy=HardDelete(),
    ),
)

# ---------------------------------------------------------------------------
# IDE / APP (SPEC 5, "IDE / APP")
# ---------------------------------------------------------------------------
_IDE: Final[tuple[Target, ...]] = (
    Target(
        id="vscode_vsixs", category=Category.IDE, risk=Risk.SAFE,
        name_vi="VSIX extension đã cache (VS Code)", name_en="Cached extension VSIXs (VS Code)",
        desc_vi="Bản .vsix tải về khi cài extension, giữ lại sau khi cài xong.",
        desc_en="The .vsix downloads kept after an extension is already installed.",
        resolver=StaticPath(r"%APPDATA%\Code\CachedExtensionVSIXs"),
        strategy=RecycleDelete(),
    ),
    Target(
        id="vscode_cacheddata", category=Category.IDE, risk=Risk.SAFE,
        name_vi="CachedData (VS Code)", name_en="CachedData (VS Code)",
        desc_vi="Bytecode V8 đã cache theo từng bản VS Code.",
        desc_en="V8 bytecode cached per VS Code build.",
        resolver=StaticPath(r"%APPDATA%\Code\CachedData"),
        strategy=HardDelete(),
    ),
    Target(
        id="vscode_cache", category=Category.IDE, risk=Risk.SAFE,
        name_vi="Cache HTTP & GPU (VS Code)", name_en="HTTP & GPU caches (VS Code)",
        desc_vi="Cache mạng, code và GPU/WebGPU của Electron trong VS Code.",
        desc_en="VS Code's Electron HTTP, code and GPU/WebGPU caches.",
        resolver=AnyOf((
            StaticPath(r"%APPDATA%\Code\Cache"),
            StaticPath(r"%APPDATA%\Code\Code Cache"),
            StaticPath(r"%APPDATA%\Code\GPUCache"),
            StaticPath(r"%APPDATA%\Code\DawnGraphiteCache"),
            StaticPath(r"%APPDATA%\Code\DawnWebGPUCache"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="vscode_crashpad", category=Category.IDE, risk=Risk.SAFE,
        name_vi="Crash dump VS Code (Crashpad)", name_en="VS Code crash dumps (Crashpad)",
        desc_vi="Bản ghi crash dump cũ của tiến trình Electron/VS Code.",
        desc_en="Old Electron/VS Code Crashpad crash reports and attachments.",
        resolver=AnyOf((
            StaticPath(r"%APPDATA%\Code\Crashpad\reports"),
            StaticPath(r"%APPDATA%\Code\Crashpad\attachments"),
        )),
        strategy=HardDelete(),
        min_age_hours=24,
    ),
    Target(
        id="vscode_workspacestorage", category=Category.IDE, risk=Risk.DANGEROUS,
        name_vi="workspaceStorage (VS Code)", name_en="workspaceStorage (VS Code)",
        desc_vi="State theo từng workspace: file đang mở, undo, dữ liệu extension.",
        desc_en="Per-workspace state: open editors, undo history, extension data.",
        resolver=StaticPath(r"%APPDATA%\Code\User\workspaceStorage"),
        strategy=RecycleDelete(),
        est_note_vi="Mất layout và state extension của các workspace đã mở.",
        est_note_en="Loses the layout and extension state of every workspace.",
    ),
    Target(
        id="vscode_logs", category=Category.IDE, risk=Risk.SAFE,
        name_vi="Log VS Code", name_en="VS Code logs",
        desc_vi="Log theo phiên của VS Code và các extension host.",
        desc_en="Per-session logs from VS Code and its extension hosts.",
        resolver=StaticPath(r"%APPDATA%\Code\logs"),
        strategy=RecycleDelete(),
        min_age_hours=24,
    ),
    Target(
        id="jetbrains_caches", category=Category.IDE, risk=Risk.SAFE,
        name_vi="Cache JetBrains", name_en="JetBrains caches",
        desc_vi="Index và cache của từng IDE JetBrains đã cài.",
        desc_en="Indexes and caches of each installed JetBrains IDE.",
        resolver=GlobPath(r"%LOCALAPPDATA%\JetBrains\*\caches", dirs_only=True),
        strategy=HardDelete(),
        est_note_vi="IDE index lại lần mở kế tiếp, mất vài phút.",
        est_note_en="The IDE re-indexes on next launch, which takes minutes.",
    ),
    Target(
        id="discord_cache", category=Category.APP, risk=Risk.SAFE,
        name_vi="Cache Discord", name_en="Discord cache",
        desc_vi="Cache HTTP, code và GPU của client Discord.",
        desc_en="The Discord client's HTTP, code and GPU caches.",
        resolver=AnyOf((
            StaticPath(r"%APPDATA%\discord\Cache"),
            StaticPath(r"%APPDATA%\discord\Code Cache"),
            StaticPath(r"%APPDATA%\discord\GPUCache"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="claude_projects", category=Category.APP, risk=Risk.DANGEROUS,
        name_vi="Transcript project Claude Code", name_en="Claude Code project transcripts",
        desc_vi="Bản ghi hội thoại và memory theo project. Không tái tạo được.",
        desc_en="Per-project conversation transcripts and memory; not regenerable.",
        resolver=StaticPath(r"~\.claude\projects"),
        strategy=RecycleDelete(),
        min_age_hours=24,
        est_note_vi="Giữ lại file mới hơn 24 h để không cắt phiên đang chạy.",
        est_note_en="Files newer than 24 h are kept so a live session survives.",
    ),
    Target(
        id="visual_studio_cache", category=Category.IDE, risk=Risk.SAFE,
        name_vi="Cache Visual Studio & Roslyn", name_en="Visual Studio & Roslyn caches",
        desc_vi="ComponentModelCache, MEF backup và cache phân tích mã Roslyn.",
        desc_en="ComponentModelCache, MEF cache backups and Roslyn analyzer caches.",
        resolver=AnyOf((
            GlobPath(
                r"%LOCALAPPDATA%\Microsoft\VisualStudio\*\ComponentModelCache",
                dirs_only=True,
            ),
            GlobPath(
                r"%LOCALAPPDATA%\Microsoft\VisualStudio\*\MEFCacheBackup",
                dirs_only=True,
            ),
            StaticPath(r"%LOCALAPPDATA%\Microsoft\VisualStudio\Roslyn\Cache"),
            StaticPath(r"%LOCALAPPDATA%\Microsoft\WebsiteCache"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="jetbrains_logs", category=Category.IDE, risk=Risk.SAFE,
        name_vi="Log IDE JetBrains", name_en="JetBrains IDE logs",
        desc_vi="Nhật ký phiên làm việc cũ của các IDE JetBrains.",
        desc_en="Historical session logs written by JetBrains IDEs.",
        resolver=GlobPath(r"%LOCALAPPDATA%\JetBrains\*\log", dirs_only=True),
        strategy=HardDelete(),
        min_age_hours=24,
    ),
    Target(
        id="zed_cache", category=Category.IDE, risk=Risk.SAFE,
        name_vi="Cache & log Zed Editor", name_en="Zed Editor cache & logs",
        desc_vi="Cache tạm và file log cũ của trình soạn thảo Zed.",
        desc_en="Temporary cache and old logs of Zed Editor.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\Zed\cache"),
            StaticPath(r"%LOCALAPPDATA%\Zed\logs"),
        )),
        strategy=HardDelete(),
        min_age_hours=24,
    ),
    Target(
        id="zed_agent_cache", category=Category.IDE, risk=Risk.REBUILDABLE,
        name_vi="Cache external agents của Zed (npx)",
        name_en="Zed external agents registry cache (npx)",
        desc_vi="Các gói runtime ACP agent do Zed tải về trong external_agents.",
        desc_en="Downloaded ACP external agent runtime packages managed by Zed.",
        resolver=StaticPath(r"%LOCALAPPDATA%\Zed\external_agents\registry\npx"),
        strategy=HardDelete(),
        rebuild_cost_vi="Zed sẽ tự tải lại gói agent ngoài khi mở tính năng AI.",
        rebuild_cost_en="Zed automatically re-downloads external agent packages on next use.",
    ),
    Target(
        id="squirrel_temp", category=Category.APP, risk=Risk.SAFE,
        name_vi="Gói cập nhật thừa Squirrel", name_en="Squirrel updater temp packages",
        desc_vi="File cài đặt thừa do trình tự cập nhật Electron/Squirrel để lại.",
        desc_en="Leftover installer packages left behind by Electron/Squirrel updaters.",
        resolver=StaticPath(r"%LOCALAPPDATA%\SquirrelTemp"),
        strategy=HardDelete(),
        min_age_hours=24,
    ),
    Target(
        id="spotify_cache", category=Category.APP, risk=Risk.SAFE,
        name_vi="Cache nhạc đệm & trình duyệt Spotify", name_en="Spotify stream & browser cache",
        desc_vi="Cache stream và trình duyệt nhúng Spotify; giữ nguyên nhạc tải offline.",
        desc_en="Spotify streaming and embedded browser cache; offline downloads untouched.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\Spotify\Data"),
            StaticPath(r"%LOCALAPPDATA%\Spotify\Browser\Cache"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="teams_cache", category=Category.APP, risk=Risk.SAFE,
        name_vi="Cache Microsoft Teams", name_en="Microsoft Teams cache",
        desc_vi="Cache mạng, code và WebView của ứng dụng Microsoft Teams.",
        desc_en="Network, code and WebView caches of Microsoft Teams.",
        resolver=AnyOf((
            StaticPath(r"%APPDATA%\Microsoft\Teams\Cache"),
            StaticPath(r"%APPDATA%\Microsoft\Teams\Code Cache"),
            StaticPath(r"%APPDATA%\Microsoft\Teams\GPUCache"),
            StaticPath(
                r"%LOCALAPPDATA%\Packages\MSTeams_8wekyb3d8bbwe"
                r"\LocalCache\Microsoft\MSTeams\EBWebView\Default\Cache"
            ),
            StaticPath(
                r"%LOCALAPPDATA%\Packages\MSTeams_8wekyb3d8bbwe"
                r"\LocalCache\Microsoft\MSTeams\EBWebView\Default\Code Cache"
            ),
            StaticPath(
                r"%LOCALAPPDATA%\Packages\MSTeams_8wekyb3d8bbwe"
                r"\LocalCache\Microsoft\MSTeams\EBWebView\Default\GPUCache"
            ),
            StaticPath(
                r"%LOCALAPPDATA%\Packages\MSTeams_8wekyb3d8bbwe"
                r"\LocalCache\Microsoft\MSTeams\EBWebView\Default\Service Worker\CacheStorage"
            ),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="slack_cache", category=Category.APP, risk=Risk.SAFE,
        name_vi="Cache ứng dụng Slack", name_en="Slack desktop cache",
        desc_vi="Cache HTTP, code, GPU và Service Worker của Slack.",
        desc_en="HTTP, code, GPU and Service Worker caches of Slack.",
        resolver=AnyOf((
            StaticPath(r"%APPDATA%\Slack\Cache"),
            StaticPath(r"%APPDATA%\Slack\Code Cache"),
            StaticPath(r"%APPDATA%\Slack\GPUCache"),
            StaticPath(r"%APPDATA%\Slack\Service Worker\CacheStorage"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="telegram_cache", category=Category.APP, risk=Risk.SAFE,
        name_vi="Cache media Telegram Desktop", name_en="Telegram Desktop media cache",
        desc_vi="Ảnh và video đệm trong Telegram, không đụng phiên đăng nhập.",
        desc_en="Cached images and media in Telegram; login session is untouched.",
        resolver=AnyOf((
            GlobPath(r"%APPDATA%\Telegram Desktop\tdata\user_data*\cache", dirs_only=True),
            GlobPath(r"%APPDATA%\Telegram Desktop\tdata\user_data*\media_cache", dirs_only=True),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="obs_logs_cache", category=Category.APP, risk=Risk.SAFE,
        name_vi="Log & cache trình duyệt OBS Studio", name_en="OBS Studio logs & browser cache",
        desc_vi="Nhật ký, crash dump và cache nguồn trình duyệt của OBS Studio.",
        desc_en="Logs, crash dumps and browser-source cache of OBS Studio.",
        resolver=AnyOf((
            StaticPath(r"%APPDATA%\obs-studio\logs"),
            StaticPath(r"%APPDATA%\obs-studio\crashes"),
            StaticPath(r"%APPDATA%\obs-studio\plugin_config\obs-browser\Cache"),
            StaticPath(r"%APPDATA%\obs-studio\plugin_config\obs-browser\Code Cache"),
            StaticPath(r"%APPDATA%\obs-studio\plugin_config\obs-browser\GPUCache"),
            StaticPath(r"%APPDATA%\obs-studio\plugin_config\obs-browser\DawnGraphiteCache"),
            StaticPath(r"%APPDATA%\obs-studio\plugin_config\obs-browser\DawnWebGPUCache"),
            StaticPath(
                r"%APPDATA%\obs-studio\plugin_config\obs-browser\Service Worker\CacheStorage"
            ),
        )),
        strategy=HardDelete(),
        min_age_hours=24,
    ),
    Target(
        id="outlook_new_cache", category=Category.APP, risk=Risk.SAFE,
        name_vi="Cache Outlook (mới)", name_en="New Outlook (Olk) cache",
        desc_vi="Cache WebView, tệp đệm và log cũ của Outlook mới; không đụng cấu hình tài khoản.",
        desc_en="WebView cache and old logs of New Outlook; account config untouched.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\Microsoft\Olk\cache"),
            StaticPath(r"%LOCALAPPDATA%\Microsoft\Olk\logs"),
            StaticPath(r"%LOCALAPPDATA%\Microsoft\Olk\EBWebView\Default\Cache"),
            StaticPath(r"%LOCALAPPDATA%\Microsoft\Olk\EBWebView\Default\Code Cache"),
            StaticPath(r"%LOCALAPPDATA%\Microsoft\Olk\EBWebView\Default\GPUCache"),
            StaticPath(
                r"%LOCALAPPDATA%\Microsoft\Olk\EBWebView\Default\Service Worker\CacheStorage"
            ),
        )),
        strategy=HardDelete(),
        min_age_hours=24,
    ),
)

# ---------------------------------------------------------------------------
# AI / ML (SPEC 5, "AI / ML")
#
# Every row here is REBUILDABLE by SPEC 4.3's definition: the bytes come back
# only over the network, and they are large. None is ticked by default.
# ---------------------------------------------------------------------------
_AI_ML: Final[tuple[Target, ...]] = (
    Target(
        id="huggingface_cache", category=Category.AI_ML, risk=Risk.REBUILDABLE,
        name_vi="Cache Hugging Face hub", name_en="Hugging Face hub cache",
        desc_vi="Model và dataset đã tải từ Hugging Face.",
        desc_en="Models and datasets downloaded from Hugging Face.",
        resolver=StaticPath(r"~\.cache\huggingface\hub"),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần dùng kế tiếp tải lại model.",
        rebuild_cost_en="The next run re-downloads the models.",
    ),
    Target(
        id="ms_playwright", category=Category.AI_ML, risk=Risk.REBUILDABLE,
        name_vi="Browser Playwright", name_en="Playwright browsers",
        desc_vi="Chromium, Firefox và WebKit do Playwright tải về.",
        desc_en="The Chromium, Firefox and WebKit builds Playwright downloads.",
        resolver=StaticPath(r"%LOCALAPPDATA%\ms-playwright"),
        strategy=HardDelete(),
        rebuild_cost_vi="Cần chạy lại playwright install (~680 MB).",
        rebuild_cost_en="Needs playwright install again (~680 MB).",
    ),
    Target(
        id="ollama_models", category=Category.AI_ML, risk=Risk.REBUILDABLE,
        name_vi="Model Ollama", name_en="Ollama models",
        desc_vi="Blob model LLM đã pull về máy.",
        desc_en="LLM model blobs pulled onto this machine.",
        resolver=StaticPath(r"~\.ollama\models"),
        strategy=HardDelete(),
        rebuild_cost_vi="Phải ollama pull lại từng model.",
        rebuild_cost_en="Each model has to be pulled again.",
    ),
    Target(
        id="torch_hub", category=Category.AI_ML, risk=Risk.REBUILDABLE,
        name_vi="Cache PyTorch hub", name_en="PyTorch hub cache",
        desc_vi="Checkpoint và model torch.hub đã tải.",
        desc_en="Checkpoints and models torch.hub has downloaded.",
        resolver=StaticPath(r"~\.cache\torch"),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần load kế tiếp tải lại checkpoint.",
        rebuild_cost_en="The next load re-downloads the checkpoints.",
    ),
    Target(
        id="puppeteer_cache", category=Category.AI_ML, risk=Risk.REBUILDABLE,
        name_vi="Cache Puppeteer", name_en="Puppeteer cache",
        desc_vi="Bản Chrome for Testing do Puppeteer tải.",
        desc_en="The Chrome for Testing builds Puppeteer downloads.",
        resolver=StaticPath(r"~\.cache\puppeteer"),
        strategy=HardDelete(),
        rebuild_cost_vi="Lần cài kế tiếp tải lại browser.",
        rebuild_cost_en="The next install re-downloads the browser.",
    ),
    Target(
        id="antigravity_sessions", category=Category.AI_ML, risk=Risk.DANGEROUS,
        name_vi="Phiên chat Antigravity (agy)", name_en="Antigravity sessions (agy)",
        desc_vi="Lịch sử transcript, task log và SQLite sessions cũ của Antigravity CLI.",
        desc_en="Historical transcripts, task logs and SQLite sessions from Antigravity CLI.",
        resolver=AnyOf((
            StaticPath(r"~\.gemini\antigravity-cli\brain"),
            StaticPath(r"~\.gemini\antigravity-cli\conversations"),
            StaticPath(r"~\.gemini\antigravity-cli\log"),
            StaticPath(r"~\.gemini\antigravity-cli\crashes"),
        )),
        strategy=AgySessionDelete(),
        min_age_hours=720,
        est_note_vi=(
            "Giữ lại phiên đang chạy (process lock) và phiên mới hơn 30 ngày "
            "để bảo toàn công việc."
        ),
        est_note_en=(
            "Keeps active sessions (process lock) and sessions newer than 30 days "
            "to preserve work."
        ),
    ),
    Target(
        id="kiro_cache", category=Category.AI_ML, risk=Risk.REBUILDABLE,
        name_vi="Cache Kiro-Cli (kas)", name_en="Kiro-Cli cache (kas)",
        desc_vi="Knowledge base và semantic cache của Kiro-Cli.",
        desc_en="Knowledge base and semantic cache of Kiro-Cli.",
        resolver=StaticPath(r"%LOCALAPPDATA%\Kiro-Cli\kas"),
        strategy=HardDelete(),
        rebuild_cost_vi="Kiro sẽ phân tích lại repo khi cần tra cứu.",
        rebuild_cost_en="Kiro re-analyzes repos on subsequent lookups.",
    ),
    Target(
        id="copilot_cache", category=Category.AI_ML, risk=Risk.SAFE,
        name_vi="Gói tải về GitHub Copilot CLI", name_en="GitHub Copilot CLI packages",
        desc_vi="Các bản package runtime đã tải của GitHub Copilot CLI.",
        desc_en="Downloaded package runtimes of GitHub Copilot CLI.",
        resolver=StaticPath(r"%LOCALAPPDATA%\copilot\pkg"),
        strategy=HardDelete(),
    ),
    Target(
        id="orca_cache", category=Category.AI_ML, risk=Risk.SAFE,
        name_vi="Cache, log & updater Orca", name_en="Orca cache, logs & updater",
        desc_vi="Bản tải pending, log cũ và cache runtime của Orca.",
        desc_en="Pending downloads, logs and runtime caches of Orca.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\orca-updater\pending"),
            StaticPath(r"%LOCALAPPDATA%\Orca\daemon-host"),
            StaticPath(r"%APPDATA%\orca\logs"),
            StaticPath(r"%APPDATA%\orca\Cache"),
            StaticPath(r"%APPDATA%\orca\Code Cache"),
            StaticPath(r"%APPDATA%\orca\GPUCache"),
            StaticPath(r"%APPDATA%\orca\DawnGraphiteCache"),
            StaticPath(r"%APPDATA%\orca\DawnWebGPUCache"),
            StaticPath(r"%APPDATA%\orca\GrShaderCache"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="grok_cli_cache", category=Category.AI_ML, risk=Risk.SAFE,
        name_vi="Bản tải cập nhật & cache Grok CLI",
        name_en="Grok CLI installer downloads & cache",
        desc_vi="Gói cập nhật cũ đã tải, marketplace cache và log tạm của Grok CLI.",
        desc_en="Leftover updater downloads, marketplace cache and logs of Grok CLI.",
        resolver=AnyOf((
            StaticPath(r"~\.grok\downloads"),
            StaticPath(r"~\.grok\marketplace-cache"),
            StaticPath(r"~\.grok\logs"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="ai_router_logs", category=Category.AI_ML, risk=Risk.SAFE,
        name_vi="Log Headroom & bản sao lưu cũ 9Router",
        name_en="Headroom proxy logs & old 9Router DB backups",
        desc_vi=(
            "Nhật ký proxy Headroom và các file sao lưu SQLite .bak cũ của 9Router; "
            "giữ nguyên DB chính."
        ),
        desc_en="Headroom proxy logs and old 9Router SQLite .bak backups; active DB untouched.",
        resolver=AnyOf((
            StaticPath(r"~\.headroom\logs"),
            StaticPath(r"%APPDATA%\9router\db\backups"),
            GlobPath(r"%APPDATA%\9router\db\*.bak*"),
        )),
        strategy=HardDelete(),
    ),
)

# ---------------------------------------------------------------------------
# TEMP (SPEC 5, "TEMP")
#
# ``min_age_hours=24`` on both temp directories is the whole safety story here: a
# running installer's working files live in %TEMP%, and deleting them mid-install
# breaks the install. Age is measured per file, not per directory.
# ---------------------------------------------------------------------------
_TEMP: Final[tuple[Target, ...]] = (
    Target(
        id="user_temp", category=Category.TEMP, risk=Risk.SAFE,
        name_vi="Temp người dùng", name_en="User temp",
        desc_vi="File tạm của mọi app chạy dưới tài khoản này.",
        desc_en="Scratch files from every app running as this user.",
        resolver=StaticPath(r"%LOCALAPPDATA%\Temp"),
        strategy=HardDelete(),
        min_age_hours=24,
        est_note_vi="File mới hơn 24 h được giữ: có thể đang được dùng.",
        est_note_en="Files newer than 24 h are kept; they may be in use.",
    ),
    Target(
        id="system_temp", category=Category.TEMP, risk=Risk.SAFE,
        name_vi="Temp hệ thống", name_en="System temp",
        desc_vi="File tạm của service và của installer chạy dưới SYSTEM.",
        desc_en="Scratch files from services and installers running as SYSTEM.",
        resolver=StaticPath(r"%SystemRoot%\Temp"),
        strategy=HardDelete(),
        admin_required=True,
        min_age_hours=24,
    ),
    Target(
        id="recycle_bin", category=Category.TEMP, risk=Risk.SAFE,
        name_vi="Thùng rác (mọi ổ)", name_en="Recycle Bin (all volumes)",
        desc_vi="Dọn thùng rác trên từng ổ cố định, không chỉ ổ C.",
        desc_en="Empties the bin on every fixed volume, not just C: (BUG-04).",
        resolver=RecycleBins(),
        strategy=WinNative("empty_recycle_bin"),
        est_note_vi="Dọn thùng rác là không hoàn tác được.",
        est_note_en="Emptying the bin cannot be undone.",
    ),
    Target(
        id="inetcache", category=Category.TEMP, risk=Risk.SAFE,
        name_vi="Cache Internet (WinINET)", name_en="Internet cache (WinINET)",
        desc_vi="Cache HTTP của Explorer, IE và các app dùng WinINET.",
        desc_en="The HTTP cache of Explorer, IE and anything using WinINET.",
        resolver=StaticPath(r"%LOCALAPPDATA%\Microsoft\Windows\INetCache"),
        strategy=HardDelete(),
    ),
    Target(
        id="thumbnail_cache", category=Category.TEMP, risk=Risk.CAUTION,
        name_vi="Cache thumbnail và icon", name_en="Thumbnail and icon cache",
        desc_vi="thumbcache_*.db và iconcache_*.db của Explorer.",
        desc_en="Explorer's thumbcache_*.db and iconcache_*.db databases.",
        resolver=StaticPath(r"%LOCALAPPDATA%\Microsoft\Windows\Explorer"),
        strategy=HardDelete(),
        est_note_vi="Explorer đang giữ các file này; thường phải khởi động lại.",
        est_note_en="Explorer holds these open; it usually has to be restarted.",
        rebuild_cost_vi="Thumbnail dựng lại dần khi mở lại từng thư mục.",
        rebuild_cost_en="Thumbnails rebuild gradually as folders are reopened.",
    ),
    Target(
        id="winget_cache", category=Category.TEMP, risk=Risk.SAFE,
        name_vi="Cache bộ cài WinGet", name_en="WinGet installer cache",
        desc_vi="Bộ cài tải về tạm thời của Windows Package Manager (WinGet).",
        desc_en="Temporary downloaded installers kept by Windows Package Manager.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\Temp\WinGet"),
            StaticPath(
                r"%LOCALAPPDATA%\Packages"
                r"\Microsoft.DesktopAppInstaller_8wekyb3d8bbwe\LocalCache"
            ),
        )),
        strategy=HardDelete(),
        min_age_hours=24,
    ),
    Target(
        id="ms_store_cache", category=Category.TEMP, risk=Risk.SAFE,
        name_vi="Cache Microsoft Store & chẩn đoán",
        name_en="Microsoft Store & diagnostics cache",
        desc_vi="Cache Store, gói chẩn đoán cũ và URL chứng chỉ Cryptnet.",
        desc_en="Store cache, old diagnostics and Cryptnet URL certificate cache.",
        resolver=AnyOf((
            StaticPath(
                r"%LOCALAPPDATA%\Packages\Microsoft.WindowsStore_8wekyb3d8bbwe\LocalCache"
            ),
            StaticPath(r"%LOCALAPPDATA%\ElevatedDiagnostics"),
            StaticPath(r"~\AppData\LocalLow\Microsoft\CryptnetUrlCache"),
        )),
        strategy=HardDelete(),
    ),
)

# ---------------------------------------------------------------------------
# SYSTEM (SPEC 5, "SYSTEM")
#
# Most of this section needs administrator, and the tiers are where v1 was most
# wrong: ``windows_logs`` was SAFE (BUG-08) although it holds the only record of
# a failed servicing operation, and the three rows that change machine
# configuration rather than delete cache are DANGEROUS.
# ---------------------------------------------------------------------------
_SYSTEM: Final[tuple[Target, ...]] = (
    Target(
        id="windows_update_dl", category=Category.SYSTEM, risk=Risk.SAFE,
        name_vi="Tải về của Windows Update", name_en="Windows Update downloads",
        desc_vi="Payload update đã cài xong, Windows tải lại được nếu cần.",
        desc_en="Update payloads already installed; Windows refetches if needed.",
        resolver=StaticPath(r"%SystemRoot%\SoftwareDistribution\Download"),
        strategy=HardDelete(),
        admin_required=True,
    ),
    Target(
        id="delivery_optimization", category=Category.SYSTEM, risk=Risk.SAFE,
        name_vi="Cache Delivery Optimization", name_en="Delivery Optimization cache",
        desc_vi="Phần update Windows chia sẻ trong mạng LAN.",
        desc_en="Update chunks Windows keeps to share on the local network.",
        resolver=StaticPath(
            r"%SystemRoot%\ServiceProfiles\NetworkService\AppData\Local"
            r"\Microsoft\Windows\DeliveryOptimization\Cache"
        ),
        strategy=HardDelete(),
        admin_required=True,
    ),
    Target(
        id="windows_logs", category=Category.SYSTEM, risk=Risk.CAUTION,
        name_vi="Log Windows", name_en="Windows logs",
        desc_vi="CBS, DISM, log servicing — chứng cứ duy nhất khi update lỗi.",
        desc_en="CBS, DISM and servicing logs: the only record of a failed update.",
        resolver=StaticPath(r"%SystemRoot%\Logs"),
        strategy=RecycleDelete(),
        admin_required=True,
        min_age_hours=24,
        est_note_vi="v1 gán SAFE (BUG-08); mất log là mất đường chẩn đoán.",
        est_note_en="v1 called this SAFE (BUG-08); losing it loses the diagnosis.",
    ),
    Target(
        id="crash_dumps", category=Category.SYSTEM, risk=Risk.SAFE,
        name_vi="Crash dump ứng dụng", name_en="Application crash dumps",
        desc_vi="Dump do app trong profile này crash sinh ra.",
        desc_en="Dumps written when an app in this profile crashed.",
        resolver=StaticPath(r"%LOCALAPPDATA%\CrashDumps"),
        strategy=RecycleDelete(),
    ),
    Target(
        id="wer_reports", category=Category.SYSTEM, risk=Risk.SAFE,
        name_vi="Báo cáo lỗi Windows (WER)", name_en="Windows Error Reporting queue",
        desc_vi="Báo cáo lỗi đang chờ gửi, ở cả profile và ProgramData.",
        desc_en="Queued error reports, in both the profile and ProgramData.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\Microsoft\Windows\WER"),
            StaticPath(r"%PROGRAMDATA%\Microsoft\Windows\WER"),
        )),
        strategy=HardDelete(),
        admin_required=True,
    ),
    Target(
        id="memory_dmp", category=Category.SYSTEM, risk=Risk.SAFE,
        name_vi="Dump kernel (MEMORY.DMP)", name_en="Kernel dumps (MEMORY.DMP)",
        desc_vi="Dump toàn bộ bộ nhớ và minidump sau khi máy dừng đột ngột.",
        desc_en="Full memory dumps and minidumps left after a bug check.",
        resolver=AnyOf((
            StaticPath(r"%SystemRoot%\MEMORY.DMP"),
            StaticPath(r"%SystemRoot%\Minidump"),
        )),
        strategy=HardDelete(),
        admin_required=True,
    ),
    Target(
        id="patch_cache", category=Category.SYSTEM, risk=Risk.CAUTION,
        name_vi="Patch cache của Windows Installer", name_en="Windows Installer patch cache",
        desc_vi="Bản lưu để sửa hoặc gỡ MSI mà không cần file gốc.",
        desc_en="Baselines that let MSI repair or uninstall without the original.",
        resolver=StaticPath(r"%SystemRoot%\Installer\$PatchCache$"),
        strategy=HardDelete(),
        admin_required=True,
        est_note_vi="Sau khi xoá, sửa hoặc gỡ MSI có thể đòi file cài gốc.",
        est_note_en="Afterwards an MSI repair may ask for the original installer.",
    ),
    Target(
        id="package_cache", category=Category.SYSTEM, risk=Risk.CAUTION,
        name_vi="Package Cache (bootstrapper)", name_en="Package Cache (bootstrapper)",
        desc_vi="Bản cài Visual Studio và VC++ redistributable giữ lại để sửa.",
        desc_en="Visual Studio and VC++ redistributable payloads kept for repair.",
        resolver=StaticPath(r"%PROGRAMDATA%\Package Cache"),
        strategy=HardDelete(),
        admin_required=True,
        est_note_vi="Sửa hoặc gỡ Visual Studio sau đó sẽ đòi tải lại.",
        est_note_en="A later Visual Studio repair will need to download again.",
    ),
    Target(
        id="prefetch", category=Category.SYSTEM, risk=Risk.CAUTION,
        name_vi="Prefetch", name_en="Prefetch",
        desc_vi="Dữ liệu Windows dùng để mở app nhanh hơn.",
        desc_en="The data Windows uses to start applications faster.",
        resolver=StaticPath(r"%SystemRoot%\Prefetch"),
        strategy=HardDelete(),
        admin_required=True,
        rebuild_cost_vi="App mở chậm hơn vài lần đầu cho tới khi dựng lại.",
        rebuild_cost_en="Apps start slower for a few launches while it rebuilds.",
    ),
    Target(
        id="windows_old", category=Category.SYSTEM, risk=Risk.CAUTION,
        name_vi="Windows.old", name_en="Windows.old",
        desc_vi="Bản Windows cũ giữ lại sau khi nâng cấp phiên bản.",
        desc_en="The previous Windows installation kept after an upgrade.",
        resolver=StaticPath(r"%SystemDrive%\Windows.old"),
        strategy=HardDelete(),
        admin_required=True,
        est_note_vi="Xoá xong là không quay về bản Windows trước được nữa.",
        est_note_en="Once removed, rolling back to the previous build is gone.",
    ),
    Target(
        id="component_store", category=Category.SYSTEM, risk=Risk.DANGEROUS,
        name_vi="Dọn component store (WinSxS)", name_en="Component store cleanup (WinSxS)",
        desc_vi="DISM bỏ bản component cũ. Không hoàn tác, chạy khá lâu.",
        desc_en="DISM drops superseded components. Not undoable, and slow.",
        resolver=Systemic("component_store"),
        strategy=WinNative("dism_component_cleanup"),
        admin_required=True,
        est_note_vi="Không đo trước được; DISM tự báo dung lượng thu hồi.",
        est_note_en="Cannot be measured up front; DISM reports what it reclaimed.",
    ),
    Target(
        id="hibernation", category=Category.SYSTEM, risk=Risk.DANGEROUS,
        name_vi="Tắt hibernation (hiberfil.sys)", name_en="Disable hibernation (hiberfil.sys)",
        desc_vi="Đổi cấu hình máy: tắt ngủ đông và cả Fast Startup.",
        desc_en="Changes machine configuration: no hibernate, no Fast Startup.",
        resolver=Systemic("hibernation"),
        strategy=WinNative("hibernate_off"),
        admin_required=True,
        est_note_vi="Bật lại bằng powercfg /hibernate on.",
        est_note_en="Reversed with powercfg /hibernate on.",
    ),
    Target(
        id="pagefile_advise", category=Category.SYSTEM, risk=Risk.CAUTION,
        name_vi="Pagefile (chỉ tư vấn)", name_en="Pagefile (advice only)",
        desc_vi="ADC không bao giờ xoá pagefile; chỉ báo size và cách đổi.",
        desc_en="ADC never deletes the pagefile; it reports size and how to change it.",
        resolver=StaticPath(r"%SystemDrive%\pagefile.sys"),
        strategy=Advise(
            reason_vi="Đổi pagefile qua System Properties, không xoá file.",
            reason_en="Resize the pagefile in System Properties; never delete it.",
        ),
        admin_required=True,
        est_note_vi="Tắt pagefile làm crash dump không ghi được và app lớn dễ hết bộ nhớ.",
        est_note_en="Disabling it breaks crash dumps and starves large apps of memory.",
    ),
    Target(
        id="directx_shader_cache", category=Category.SYSTEM, risk=Risk.SAFE,
        name_vi="Cache Shader DirectX (D3DSCache)", name_en="DirectX Shader Cache (D3DSCache)",
        desc_vi="Shader đồ hoạ DirectX đã biên dịch, Windows tự tạo lại khi cần.",
        desc_en="Compiled DirectX graphics shaders; regenerated on demand by Windows.",
        resolver=StaticPath(r"%LOCALAPPDATA%\D3DSCache"),
        strategy=HardDelete(),
    ),
    Target(
        id="gpu_shader_caches", category=Category.SYSTEM, risk=Risk.SAFE,
        name_vi="Cache Shader GPU (NVIDIA / AMD / Intel)",
        name_en="GPU Shader Caches (NVIDIA / AMD / Intel)",
        desc_vi="Cache shader đã biên dịch của driver đồ hoạ NVIDIA, AMD và Intel.",
        desc_en="Compiled graphics shader caches of NVIDIA, AMD and Intel drivers.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\NVIDIA\DXCache"),
            StaticPath(r"%LOCALAPPDATA%\NVIDIA\GLCache"),
            StaticPath(r"%LOCALAPPDATA%\NVIDIA\OptixCache"),
            StaticPath(r"%LOCALAPPDATA%\NVIDIA Corporation\NV_Cache"),
            StaticPath(r"%LOCALAPPDATA%\AMD\DxCache"),
            StaticPath(r"%LOCALAPPDATA%\AMD\GLCache"),
            StaticPath(r"%LOCALAPPDATA%\AMD\VkCache"),
            StaticPath(r"%LOCALAPPDATA%\Intel\ShaderCache"),
            StaticPath(r"%LOCALAPPDATA%\Intel\ShaderCache2"),
            StaticPath(r"~\AppData\LocalLow\Intel\ShaderCache"),
            StaticPath(r"~\AppData\LocalLow\Intel\ShaderCache2"),
            StaticPath(r"~\AppData\LocalLow\NVIDIA\PerDriverVersion\DXCache"),
            StaticPath(r"~\AppData\LocalLow\AMD\DxCache"),
        )),
        strategy=HardDelete(),
    ),
    Target(
        id="windows_defender_cache", category=Category.SYSTEM, risk=Risk.SAFE,
        name_vi="Cache & log cũ Windows Defender",
        name_en="Windows Defender cache & old logs",
        desc_vi="Cache quét và log hỗ trợ cũ của Defender; không đụng mẫu virus.",
        desc_en="Old Defender scan cache and support logs; definitions untouched.",
        resolver=AnyOf((
            StaticPath(
                r"%PROGRAMDATA%\Microsoft\Windows Defender\Scans\History\CacheManager"
            ),
            StaticPath(r"%PROGRAMDATA%\Microsoft\Windows Defender\Support"),
        )),
        strategy=HardDelete(),
        admin_required=True,
        min_age_hours=24,
    ),
)

# ---------------------------------------------------------------------------
# VM / VIRTUALIZATION (SPEC 5, "VM / VIRTUALIZATION")
#
# Three of these four are ``Advise`` on purpose. Compacting a VHDX and resizing
# VSS storage need prechecks and a screen of their own -- is Docker Desktop
# stopped, is a container running (BUG-11), where does the diskpart script go
# (BUG-10) -- and P5 builds those. Until then the honest answer is the size, the
# real path, and the instruction; a checkbox that silently ran diskpart would be
# exactly the class of surprise BUG-09 already inflicted on this machine.
# ---------------------------------------------------------------------------
_VM: Final[tuple[Target, ...]] = (
    Target(
        id="docker_prune", category=Category.VM, risk=Risk.CAUTION,
        name_vi="Dọn rác Docker", name_en="Docker prune",
        desc_vi="Bỏ container đã dừng, image mồ côi, network và build cache.",
        desc_en="Removes stopped containers, dangling images, networks, build cache.",
        resolver=ToolPresence("docker"),
        strategy=ToolCommand(("docker", "system", "prune", "-f")),
        est_note_vi="Docker tự báo số thu hồi; file VHDX chưa nhỏ lại.",
        est_note_en="Docker reports its own reclaim; the VHDX does not shrink yet.",
        rebuild_cost_vi="Build kế tiếp mất cache, phải build lại từ đầu.",
        rebuild_cost_en="The next build has no cache and starts from scratch.",
    ),
    Target(
        id="docker_vhdx_compact", category=Category.VM, risk=Risk.DANGEROUS,
        name_vi="Nén VHDX của Docker", name_en="Compact Docker VHDX",
        desc_vi="Ổ ảo Docker giữ nguyên size sau khi xoá dữ liệu bên trong.",
        desc_en="Docker's virtual disks keep their size after data inside is freed.",
        resolver=AnyOf((
            StaticPath(r"%LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx"),
            StaticPath(r"%LOCALAPPDATA%\Docker\wsl\main\ext4.vhdx"),
            StaticPath(r"%PROGRAMDATA%\DockerDesktop\vm-data\DockerDesktop.vhdx"),
        )),
        strategy=Advise(
            reason_vi="Cần tắt Docker Desktop trước; màn hình riêng ở P5.",
            reason_en="Needs Docker Desktop stopped; its own screen lands in P5.",
            handled_by="docker_prune",
        ),
        admin_required=True,
        standalone=True,
        est_note_vi="Số hiện ra là size file VHDX, không phải phần thu hồi được.",
        est_note_en="The number shown is the VHDX file size, not the reclaimable part.",
    ),
    Target(
        id="wsl_distro_vhdx", category=Category.VM, risk=Risk.DANGEROUS,
        name_vi="Nén VHDX của distro WSL", name_en="Compact WSL distro VHDX",
        desc_vi="ext4.vhdx của distro cài từ Store, cũng không tự nhỏ lại.",
        desc_en="The ext4.vhdx of a Store-installed distro; also never shrinks.",
        resolver=GlobPath(r"%LOCALAPPDATA%\Packages\*\LocalState\ext4.vhdx"),
        strategy=Advise(
            reason_vi="Cần wsl --shutdown rồi nén; màn hình riêng ở P5.",
            reason_en="Needs wsl --shutdown then a compact; own screen in P5.",
        ),
        admin_required=True,
        standalone=True,
        est_note_vi="Nén sai lúc distro đang chạy có thể làm hỏng filesystem ext4 bên trong.",
        est_note_en="Compacting while the distro runs can corrupt the ext4 filesystem inside.",
    ),
    Target(
        id="vss_manage", category=Category.VM, risk=Risk.DANGEROUS,
        name_vi="Shadow copy / System Restore", name_en="Shadow copies / System Restore",
        desc_vi="Xem, xoá shadow copy và đặt lại giới hạn dung lượng.",
        desc_en="View and delete shadow copies, and reset the storage limit.",
        resolver=Systemic("vss"),
        strategy=Advise(
            reason_vi="Ba hành động tách biệt, không phải một checkbox (BUG-09).",
            reason_en="Three separate actions, not one checkbox (BUG-09).",
        ),
        admin_required=True,
        standalone=True,
        est_note_vi="Trên máy này giới hạn còn 2.00 GB do v1 đặt lại.",
        est_note_en="On this machine the limit is still 2.00 GB, set by v1.",
    ),
    Target(
        id="docker_builder_cache", category=Category.VM, risk=Risk.REBUILDABLE,
        name_vi="Build cache Docker", name_en="Docker build cache",
        desc_vi="Build cache và các layer thừa của Docker daemon.",
        desc_en="Docker daemon build cache and dangling layers.",
        resolver=ToolPresence("docker"),
        strategy=ToolCommand(("docker", "builder", "prune", "-f")),
        rebuild_cost_vi="Lần build image kế tiếp sẽ kéo và dựng lại layer.",
        rebuild_cost_en="The next image build re-pulls and rebuilds layers.",
    ),
)


# ---------------------------------------------------------------------------
# The catalogue, and the only ways to reach it
# ---------------------------------------------------------------------------
def _index(rows: tuple[Target, ...]) -> dict[str, Target]:
    """``id -> Target``, refusing a duplicate id rather than dropping a row.

    A dict comprehension would silently keep the last of two rows sharing an id,
    and the catalogue would then be one target short with nothing to show it.
    """
    out: dict[str, Target] = {}
    for row in rows:
        if row.id in out:
            raise ValueError(f"duplicate target id in the catalogue: {row.id}")
        out[row.id] = row
    return out


_CATALOG: Final[tuple[Target, ...]] = _DEV + _BROWSER + _IDE + _AI_ML + _TEMP + _SYSTEM + _VM
_BY_ID: Final[dict[str, Target]] = _index(_CATALOG)

# Presets are a decision this module makes, not a SPEC table (see the module
# docstring). DANGEROUS is absent from both by construction, which is the
# structural half of the BUG-09 fix -- ``vss_cleanup`` could not be dragged back
# into Deep without editing this literal.
PRESETS: Final[dict[str, tuple[Risk, ...]]] = {
    "safe": (Risk.SAFE,),
    "deep": (Risk.SAFE, Risk.REBUILDABLE, Risk.CAUTION),
}


def catalog() -> tuple[Target, ...]:
    """Every target, in catalogue order. Nothing is resolved by this call."""
    return _CATALOG


def ids() -> tuple[str, ...]:
    return tuple(_BY_ID)


def by_id(target_id: str) -> Target:
    """The target with this id, or ``KeyError``.

    The bridge's only path from a UI string to a set of real paths (SEC-02): the
    UI names a target, Python owns the path.
    """
    return _BY_ID[target_id]


def find(target_id: str) -> Target | None:
    """``by_id`` for a caller that treats an unknown id as an ordinary answer."""
    return _BY_ID.get(target_id)


def by_category(category: Category) -> tuple[Target, ...]:
    return tuple(row for row in _CATALOG if row.category is category)


def by_risk(risk: Risk) -> tuple[Target, ...]:
    return tuple(row for row in _CATALOG if row.risk is risk)


def in_preset(target: Target, name: str) -> bool:
    """Whether *target* is ticked by the named preset.

    ``standalone`` rows are excluded whatever their tier: a preset is a set of
    checkboxes, and those rows are not checkboxes.
    """
    risks = PRESETS[name]
    return not target.standalone and target.risk in risks


def preset(name: str) -> tuple[Target, ...]:
    """The targets a preset ticks, or ``KeyError`` naming the valid presets."""
    if name not in PRESETS:
        raise KeyError(f"unknown preset {name!r}; expected one of {sorted(PRESETS)}")
    return tuple(row for row in _CATALOG if in_preset(row, name))


def schedulable() -> tuple[Target, ...]:
    """What an unattended run may touch (SPEC 6.5): SAFE, and nothing else.

    Narrower than the Safe preset in intent even where it matches in extension
    today: a scheduled run has nobody watching it, so a tier that asks the user
    to weigh a rebuild cost has no business in one.
    """
    return tuple(
        row for row in _CATALOG if row.risk is Risk.SAFE and not row.standalone
    )


def catalog_as_dicts() -> list[dict[str, Any]]:
    """The catalogue as the bridge sends it: metadata only, still no paths."""
    return [row.as_dict() for row in _CATALOG]
