#!/usr/bin/env python3
"""MALL Per-Dyno Buildpack & Runtime Package Manager.

Installs Heroku buildpacks, portable runtimes (FFmpeg, Node.js, Deno, Playwright),
and rootless APT packages strictly inside an isolated dyno slot (/tmp/mall/bp_env<slot>)
so buildpacks added to one dyno (e.g., mall1) affect ONLY that dyno.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Callable

TIMEOUT = 120

PRESET_CATALOG: dict[str, dict[str, str]] = {
    "ffmpeg": {
        "name": "FFmpeg + FFprobe (Static Master)",
        "slug": "ffmpeg",
        "url": "https://github.com/jonathanong/heroku-buildpack-ffmpeg-latest",
        "description": "Installs static ffmpeg & ffprobe binaries for audio/video streaming & Telegram voice/music bots.",
        "binaries": "ffmpeg, ffprobe",
    },
    "deno": {
        "name": "Deno Runtime (yt-dlp Cipher Solver)",
        "slug": "deno",
        "url": "https://github.com/chibat/heroku-buildpack-deno",
        "description": "Installs portable Deno JS runtime in this dyno for yt-dlp YouTube signature/n-challenge solving.",
        "binaries": "deno",
    },
    "nodejs": {
        "name": "Node.js 20 LTS + NPM",
        "slug": "nodejs",
        "url": "https://github.com/heroku/heroku-buildpack-nodejs",
        "description": "Installs isolated Node.js 20 LTS, npm, and npx in this dyno and runs npm install if package.json exists.",
        "binaries": "node, npm, npx",
    },
    "golang": {
        "name": "Go (Golang) Toolchain",
        "slug": "golang",
        "url": "https://github.com/heroku/heroku-buildpack-go",
        "description": "Installs isolated Go toolchain in this dyno to compile and run Go bots (go.mod / main.go).",
        "binaries": "go, gofmt",
    },
    "apt": {
        "name": "Heroku APT Buildpack (Rootless .deb Unpacker)",
        "slug": "apt",
        "url": "https://github.com/heroku/heroku-buildpack-apt",
        "description": "Installs Debian/Ubuntu packages from Aptfile or APT_PACKAGES_<N> strictly inside this dyno.",
        "binaries": "dpkg-deb, apt-get",
    },
    "gcc": {
        "name": "GCC / Build-Essential (tgcrypto & Native C Compiler)",
        "slug": "gcc",
        "url": "https://github.com/heroku/heroku-buildpack-apt#gcc",
        "description": "Unpacks gcc, libc6-dev, and make inside this dyno to compile tgcrypto and native C extensions.",
        "binaries": "gcc, make",
    },
    "aria2": {
        "name": "Aria2 High-Speed Downloader",
        "slug": "aria2",
        "url": "https://github.com/heroku/heroku-buildpack-apt#aria2",
        "description": "Installs aria2c multi-connection downloader inside this dyno.",
        "binaries": "aria2c",
    },
    "mediainfo": {
        "name": "MediaInfo CLI",
        "slug": "mediainfo",
        "url": "https://github.com/heroku/heroku-buildpack-apt#mediainfo",
        "description": "Installs mediainfo CLI and shared libraries in this dyno.",
        "binaries": "mediainfo",
    },
    "webp": {
        "name": "WebP Tools (cwebp / dwebp)",
        "slug": "webp",
        "url": "https://github.com/heroku/heroku-buildpack-apt#webp",
        "description": "Installs cwebp, dwebp, and libwebp for sticker/image bots in this dyno.",
        "binaries": "cwebp, dwebp",
    },
    "yt-dlp": {
        "name": "yt-dlp Latest Binary",
        "slug": "yt-dlp",
        "url": "https://github.com/yt-dlp/yt-dlp",
        "description": "Installs latest standalone yt-dlp binary into this dyno's PATH.",
        "binaries": "yt-dlp",
    },
    "playwright": {
        "name": "Playwright Chromium (Isolated Browser)",
        "slug": "playwright",
        "url": "https://github.com/mxschmitt/heroku-playwright-buildpack",
        "description": "Installs Playwright & headless Chromium strictly inside this dyno's /tmp storage.",
        "binaries": "playwright",
    },
}

URL_TO_PRESET: dict[str, str] = {
    "jonathanong/heroku-buildpack-ffmpeg-latest": "ffmpeg",
    "heroku/heroku-buildpack-nodejs": "nodejs",
    "heroku/nodejs": "nodejs",
    "heroku/heroku-buildpack-go": "golang",
    "heroku/go": "golang",
    "chibat/heroku-buildpack-deno": "deno",
    "heroku/heroku-buildpack-apt": "apt",
    "heroku-community/apt": "apt",
    "mxschmitt/heroku-playwright-buildpack": "playwright",
}


def parse_buildpack_list(raw: str) -> list[str]:
    """Parse comma, newline, semicolon, or whitespace separated buildpack specs."""
    if not raw:
        return []
    items: list[str] = []
    for token in re.split(r"[\n,;]+", raw):
        cleaned = token.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        for part in cleaned.split():
            p = part.strip()
            if p and p not in items:
                items.append(p)
    return items


def parse_apt_packages(raw: str, project_root: Path | None = None) -> list[str]:
    """Collect APT package names from APT_PACKAGES_<slot> and optional <root>/Aptfile."""
    packages: list[str] = []
    sources = [raw or ""]
    if project_root:
        aptfile = project_root / "Aptfile"
        if aptfile.is_file():
            try:
                sources.append(aptfile.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
    for src in sources:
        for line in src.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            for token in re.split(r"[\s,;]+", line):
                pkg = token.strip()
                if pkg and re.fullmatch(r"[A-Za-z0-9.+:_-]+", pkg) and pkg not in packages:
                    packages.append(pkg)
    return packages


def _download_file(url: str, dest: Path, token: str | None = None) -> None:
    headers = {"User-Agent": "MALL-PerDyno-Buildpack/2.0"}
    if token and ("github.com" in url or "githubusercontent.com" in url):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


def _make_executable(path: Path) -> None:
    if path.is_file():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _prepend_env_path(env: dict[str, str], key: str, new_paths: list[Path]) -> None:
    valid = [str(p) for p in new_paths if p.exists()]
    if not valid:
        return
    existing = env.get(key, "")
    combined = valid + ([existing] if existing else [])
    env[key] = os.pathsep.join(combined)


def _write_profile_d_script(project_root: Path, name: str, content: str) -> Path:
    profile_dir = project_root / ".profile.d"
    profile_dir.mkdir(parents=True, exist_ok=True)
    script_path = profile_dir / f"{name}.sh"
    script_path.write_text(content, encoding="utf-8")
    _make_executable(script_path)
    return script_path


class DynoBuildpackEngine:
    """Isolated Buildpack & Runtime Installer for a single MALL Dyno Slot (1..5)."""

    def __init__(
        self,
        slot: int,
        base_dir: Path,
        project_root: Path,
        venv_dir: Path,
        log_fn: Callable[[str], None] | None = None,
        github_token: str | None = None,
    ) -> None:
        self.slot = slot
        self.base_dir = base_dir
        self.project_root = project_root
        self.venv_dir = venv_dir
        self.log = log_fn or (lambda msg: print(f"[MALL-BP#{slot}] {msg}", flush=True))
        self.github_token = github_token

        self.bp_root = base_dir / f"bp_env{slot}"
        self.bin_dir = self.bp_root / "bin"
        self.lib_dir = self.bp_root / "lib"
        self.apt_root = self.bp_root / "apt_root"
        self.cache_dir = base_dir / f"bp_cache{slot}"
        self.env_dir = base_dir / f"bp_vars{slot}"
        self.manifest_file = self.bp_root / "installed_buildpacks.json"

        for d in (self.bp_root, self.bin_dir, self.lib_dir, self.cache_dir, self.env_dir):
            d.mkdir(parents=True, exist_ok=True)

    def isolated_bin_dirs(self) -> list[Path]:
        return [
            self.bin_dir,
            self.bp_root / "node" / "bin",
            self.bp_root / "go" / "bin",
            self.bp_root / "gopath" / "bin",
            self.project_root / "node_modules" / ".bin",
            self.apt_root / "usr" / "bin",
            self.apt_root / "usr" / "sbin",
            self.apt_root / "bin",
            self.apt_root / "sbin",
            self.apt_root / "usr" / "games",
            self.project_root / ".heroku" / "node" / "bin",
            self.project_root / ".heroku" / "python" / "bin",
            self.project_root / ".apt" / "usr" / "bin",
            self.project_root / ".apt" / "bin",
            self.project_root / "vendor" / "ffmpeg",
            self.project_root / "bin",
            self.venv_dir / "bin",
        ]

    def _populate_env_dir(self, child_env: dict[str, str]) -> None:
        """Populate Heroku-compatible ENV_DIR files for bin/compile."""
        if self.env_dir.exists():
            shutil.rmtree(self.env_dir, ignore_errors=True)
        self.env_dir.mkdir(parents=True, exist_ok=True)
        deny = {"PATH", "GIT_DIR", "CPATH", "CPPATH", "LD_PRELOAD", "LIBRARY_PATH", "LD_LIBRARY_PATH"}
        for k, v in child_env.items():
            if k in deny or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                continue
            try:
                (self.env_dir / k).write_text(str(v), encoding="utf-8")
            except OSError:
                pass

    def apply_base_paths(self, child_env: dict[str, str]) -> None:
        """Inject this dyno's isolated buildpack bin, node, and apt paths into child_env."""
        _prepend_env_path(child_env, "PATH", self.isolated_bin_dirs())

        arch = platform.machine() or "x86_64"
        lib_candidates = [
            self.lib_dir,
            self.apt_root / "usr" / "lib" / f"{arch}-linux-gnu",
            self.apt_root / "lib" / f"{arch}-linux-gnu",
            self.apt_root / "usr" / "lib",
            self.apt_root / "lib",
            self.project_root / ".apt" / "usr" / "lib" / f"{arch}-linux-gnu",
            self.project_root / ".apt" / "usr" / "lib",
        ]
        _prepend_env_path(child_env, "LD_LIBRARY_PATH", lib_candidates)
        _prepend_env_path(child_env, "LIBRARY_PATH", lib_candidates)

        inc_candidates = [
            self.apt_root / "usr" / "include",
            self.apt_root / "usr" / "include" / f"{arch}-linux-gnu",
            self.project_root / ".apt" / "usr" / "include",
        ]
        _prepend_env_path(child_env, "CPATH", inc_candidates)
        _prepend_env_path(child_env, "C_INCLUDE_PATH", inc_candidates)
        _prepend_env_path(child_env, "CPLUS_INCLUDE_PATH", inc_candidates)

        pkg_candidates = [
            self.apt_root / "usr" / "lib" / f"{arch}-linux-gnu" / "pkgconfig",
            self.apt_root / "usr" / "lib" / "pkgconfig",
            self.apt_root / "usr" / "share" / "pkgconfig",
        ]
        _prepend_env_path(child_env, "PKG_CONFIG_PATH", pkg_candidates)

        browsers_dir = self.bp_root / "playwright_browsers"
        if browsers_dir.exists():
            child_env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_dir)

        go_root = self.bp_root / "go"
        if (go_root / "bin" / "go").is_file():
            child_env["GOROOT"] = str(go_root)
        gopath = self.bp_root / "gopath"
        gocache = self.cache_dir / "gocache"
        gomodcache = self.cache_dir / "gomodcache"
        if go_root.exists() or shutil.which("go", path=child_env.get("PATH")):
            gopath.mkdir(parents=True, exist_ok=True)
            gocache.mkdir(parents=True, exist_ok=True)
            gomodcache.mkdir(parents=True, exist_ok=True)
            child_env.setdefault("GOPATH", str(gopath))
            child_env.setdefault("GOCACHE", str(gocache))
            child_env.setdefault("GOMODCACHE", str(gomodcache))

    def _source_profile_d(self, child_env: dict[str, str]) -> None:
        """Source all <project_root>/.profile.d/*.sh scripts generated by Heroku buildpacks."""
        profile_dir = self.project_root / ".profile.d"
        if not profile_dir.is_dir():
            return
        scripts = sorted(profile_dir.glob("*.sh"))
        if not scripts:
            return
        source_cmds = [f'export HOME={shlex.quote(str(self.project_root))}']
        for script in scripts:
            source_cmds.append(f'. {shlex.quote(str(script))} >/dev/null 2>&1 || true')
        source_cmds.append("env -0")
        cmd = " && ".join(source_cmds)
        try:
            proc = subprocess.run(
                ["bash", "-c", cmd],
                cwd=self.project_root,
                env=child_env,
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                for entry in proc.stdout.split(b"\x00"):
                    if not entry or b"=" not in entry:
                        continue
                    k, v = entry.split(b"=", 1)
                    key_str = k.decode("utf-8", errors="ignore")
                    val_str = v.decode("utf-8", errors="ignore")
                    if key_str and key_str not in ("_", "SHLVL", "PWD"):
                        child_env[key_str] = val_str
        except Exception as exc:
            self.log(f"Warning: could not source .profile.d scripts: {exc}")

    def _install_preset_ffmpeg(self, _child_env: dict[str, str]) -> str:
        ffmpeg_bin = self.bin_dir / "ffmpeg"
        ffprobe_bin = self.bin_dir / "ffprobe"
        if ffmpeg_bin.is_file() and ffprobe_bin.is_file():
            return "FFmpeg & FFprobe already cached in dyno"

        self.log(f"[Dyno {self.slot}] Installing FFmpeg + FFprobe static build...")
        arch = platform.machine().lower()
        if "aarch64" in arch or "arm64" in arch:
            url = "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz"
        else:
            url = "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz"

        archive = self.cache_dir / "ffmpeg-static.tar.xz"
        try:
            _download_file(url, archive)
            extract_tmp = self.cache_dir / "ffmpeg_extract"
            if extract_tmp.exists():
                shutil.rmtree(extract_tmp)
            extract_tmp.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive, "r:xz") as tar:
                for member in tar.getmembers():
                    base = Path(member.name).name
                    if base in ("ffmpeg", "ffprobe") and member.isfile():
                        src = tar.extractfile(member)
                        if src:
                            target = self.bin_dir / base
                            with target.open("wb") as out:
                                shutil.copyfileobj(src, out)
                            _make_executable(target)
            shutil.rmtree(extract_tmp, ignore_errors=True)
        except Exception as exc:
            self.log(f"[Dyno {self.slot}] Static FFmpeg download failed ({exc}), trying rootless APT fallback...")
            self._install_apt_packages(["ffmpeg"])

        _write_profile_d_script(
            self.project_root,
            "00_mall_ffmpeg",
            f'export PATH="{self.bin_dir}:$PATH"\n',
        )
        return "Installed ffmpeg & ffprobe in dyno bin"

    def _install_preset_deno(self, _child_env: dict[str, str]) -> str:
        deno_bin = self.bin_dir / "deno"
        if deno_bin.is_file():
            return "Deno already cached in dyno"

        self.log(f"[Dyno {self.slot}] Installing portable Deno runtime...")
        arch = platform.machine().lower()
        target_triple = "aarch64-unknown-linux-gnu" if ("aarch64" in arch or "arm64" in arch) else "x86_64-unknown-linux-gnu"
        url = f"https://github.com/denoland/deno/releases/latest/download/deno-{target_triple}.zip"
        archive = self.cache_dir / "deno.zip"
        _download_file(url, archive)
        with zipfile.ZipFile(archive) as zf:
            for name in zf.namelist():
                if Path(name).name == "deno":
                    with zf.open(name) as src, deno_bin.open("wb") as out:
                        shutil.copyfileobj(src, out)
                    _make_executable(deno_bin)
                    break
        archive.unlink(missing_ok=True)
        _write_profile_d_script(
            self.project_root,
            "01_mall_deno",
            f'export PATH="{self.bin_dir}:$PATH"\n',
        )
        return "Installed Deno runtime in dyno bin"

    def _install_preset_nodejs(self, child_env: dict[str, str]) -> str:
        node_dir = self.bp_root / "node"
        node_bin = node_dir / "bin" / "node"
        explicit_ver = (
            child_env.get("NODE_VERSION", "").strip()
            or os.getenv(f"NODE_VERSION_{self.slot}", "").strip()
        )
        system_node = shutil.which("node", path=child_env.get("PATH"))
        system_npm = shutil.which("npm", path=child_env.get("PATH"))

        if not explicit_ver and system_node and system_npm and not node_bin.is_file():
            self.log(f"[Dyno {self.slot}] Using pre-installed Node.js at {system_node}")
            return f"Using pre-installed Node.js ({system_node})"

        node_ver = explicit_ver or "20.18.1"
        if not node_bin.is_file():
            self.log(f"[Dyno {self.slot}] Installing Node.js v{node_ver} LTS...")
            arch = platform.machine().lower()
            node_arch = "arm64" if ("aarch64" in arch or "arm64" in arch) else "x64"
            url = f"https://nodejs.org/dist/v{node_ver}/node-v{node_ver}-linux-{node_arch}.tar.xz"
            archive = self.cache_dir / f"node-v{node_ver}.tar.xz"
            _download_file(url, archive)
            if node_dir.exists():
                shutil.rmtree(node_dir)
            node_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive, "r:xz") as tar:
                for member in tar.getmembers():
                    parts = PurePosixPath(member.name).parts
                    if len(parts) < 2:
                        continue
                    rel = Path(*parts[1:])
                    target = (node_dir / rel).resolve()
                    if node_dir.resolve() not in target.parents and target != node_dir.resolve():
                        continue
                    member_copy = member
                    member_copy.name = str(rel)
                    tar.extract(member_copy, path=node_dir)
            archive.unlink(missing_ok=True)

        _prepend_env_path(child_env, "PATH", [node_dir / "bin"])
        _write_profile_d_script(
            self.project_root,
            "02_mall_nodejs",
            f'export PATH="{node_dir / "bin"}:$PATH"\n',
        )
        return f"Installed Node.js v{node_ver} & npm in dyno"

    def _install_preset_golang(self, child_env: dict[str, str]) -> str:
        go_dir = self.bp_root / "go"
        go_bin = go_dir / "bin" / "go"
        gopath = self.bp_root / "gopath"
        gocache = self.cache_dir / "gocache"
        gomodcache = self.cache_dir / "gomodcache"
        for d in (gopath, gocache, gomodcache):
            d.mkdir(parents=True, exist_ok=True)

        explicit_ver = (
            child_env.get("GO_VERSION", "").strip()
            or os.getenv(f"GO_VERSION_{self.slot}", "").strip()
        )
        system_go = shutil.which("go", path=child_env.get("PATH"))
        if not explicit_ver and system_go and not go_bin.is_file():
            child_env["GOPATH"] = str(gopath)
            child_env["GOCACHE"] = str(gocache)
            child_env["GOMODCACHE"] = str(gomodcache)
            self.log(f"[Dyno {self.slot}] Using pre-installed Go at {system_go}")
            return f"Using pre-installed Go ({system_go})"

        go_ver = explicit_ver or "1.23.4"
        if not go_bin.is_file():
            self.log(f"[Dyno {self.slot}] Installing Go v{go_ver} toolchain...")
            arch = platform.machine().lower()
            go_arch = "arm64" if ("aarch64" in arch or "arm64" in arch) else "amd64"
            url = f"https://go.dev/dl/go{go_ver}.linux-{go_arch}.tar.gz"
            archive = self.cache_dir / f"go{go_ver}.tar.gz"
            _download_file(url, archive)
            if go_dir.exists():
                shutil.rmtree(go_dir)
            go_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive, "r:gz") as tar:
                for member in tar.getmembers():
                    parts = PurePosixPath(member.name).parts
                    if len(parts) < 2:
                        continue
                    rel = Path(*parts[1:])
                    target = (go_dir / rel).resolve()
                    if go_dir.resolve() not in target.parents and target != go_dir.resolve():
                        continue
                    member_copy = member
                    member_copy.name = str(rel)
                    tar.extract(member_copy, path=go_dir)
            archive.unlink(missing_ok=True)

        child_env["GOROOT"] = str(go_dir)
        child_env["GOPATH"] = str(gopath)
        child_env["GOCACHE"] = str(gocache)
        child_env["GOMODCACHE"] = str(gomodcache)
        _prepend_env_path(child_env, "PATH", [go_dir / "bin", gopath / "bin"])
        _write_profile_d_script(
            self.project_root,
            "02_mall_golang",
            (
                f'export GOROOT="{go_dir}"\n'
                f'export GOPATH="{gopath}"\n'
                f'export GOCACHE="{gocache}"\n'
                f'export GOMODCACHE="{gomodcache}"\n'
                f'export PATH="{go_dir / "bin"}:{gopath / "bin"}:$PATH"\n'
            ),
        )
        return f"Installed Go v{go_ver} toolchain in dyno"

    def _install_preset_ytdlp(self, _child_env: dict[str, str]) -> str:
        ytdlp_bin = self.bin_dir / "yt-dlp"
        self.log(f"[Dyno {self.slot}] Installing standalone yt-dlp binary...")
        url = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux"
        try:
            _download_file(url, ytdlp_bin)
            _make_executable(ytdlp_bin)
        except Exception:
            python_bin = self.venv_dir / "bin" / "python"
            if python_bin.is_file():
                subprocess.run([str(python_bin), "-m", "pip", "install", "-U", "yt-dlp"], check=False)
        return "Installed latest yt-dlp in dyno"

    def _install_preset_playwright(self, child_env: dict[str, str]) -> str:
        self.log(f"[Dyno {self.slot}] Installing Playwright & headless Chromium in dyno...")
        python_bin = self.venv_dir / "bin" / "python"
        browsers_dir = self.bp_root / "playwright_browsers"
        browsers_dir.mkdir(parents=True, exist_ok=True)
        child_env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers_dir)
        if python_bin.is_file():
            subprocess.run(
                [str(python_bin), "-m", "pip", "install", "--no-input", "playwright"],
                cwd=self.project_root,
                env=child_env,
                check=False,
            )
            subprocess.run(
                [str(python_bin), "-m", "playwright", "install", "chromium"],
                cwd=self.project_root,
                env=child_env,
                check=False,
            )
        _write_profile_d_script(
            self.project_root,
            "04_mall_playwright",
            f'export PLAYWRIGHT_BROWSERS_PATH="{browsers_dir}"\n',
        )
        return "Installed Playwright + Chromium in dyno"

    def _install_apt_packages(self, packages: list[str]) -> str:
        if not packages:
            return "No APT packages specified"
        if not shutil.which("apt-get") or not shutil.which("dpkg-deb"):
            return f"System apt-get/dpkg-deb unavailable on this host; skipped {packages}"

        self.log(f"[Dyno {self.slot}] Rootless APT installing for dyno {self.slot} only: {', '.join(packages)}")
        apt_work = self.cache_dir / "apt"
        archives_dir = apt_work / "cache" / "archives"
        lists_dir = apt_work / "state" / "lists"
        status_file = apt_work / "state" / "status"
        for d in (archives_dir / "partial", lists_dir / "partial"):
            d.mkdir(parents=True, exist_ok=True)
        if not status_file.exists():
            status_file.write_text("", encoding="utf-8")
        self.apt_root.mkdir(parents=True, exist_ok=True)

        apt_opts = [
            "-o", "Debug::NoLocking=true",
            "-o", f"Dir::Cache={apt_work / 'cache'}",
            "-o", f"Dir::State={apt_work / 'state'}",
            "-o", f"Dir::State::status={status_file}",
            "-o", "APT::Get::AllowUnauthenticated=true",
            "-o", "Acquire::AllowInsecureRepositories=true",
        ]
        subprocess.run(
            ["apt-get", *apt_opts, "update", "-qq"],
            capture_output=True,
            check=False,
            timeout=120,
        )
        subprocess.run(
            ["apt-get", *apt_opts, "-y", "--allow-downgrades", "--allow-remove-essential",
             "--allow-change-held-packages", "-d", "install", "--reinstall", *packages],
            capture_output=True,
            check=False,
            timeout=180,
        )
        debs = list(archives_dir.glob("*.deb"))
        for deb in debs:
            subprocess.run(["dpkg-deb", "-x", str(deb), str(self.apt_root)], check=False)

        for pc in self.apt_root.rglob("*.pc"):
            try:
                txt = pc.read_text(encoding="utf-8", errors="ignore")
                txt = re.sub(r"^prefix=/usr", f"prefix={self.apt_root}/usr", txt, flags=re.MULTILINE)
                pc.write_text(txt, encoding="utf-8")
            except OSError:
                pass

        _write_profile_d_script(
            self.project_root,
            "03_mall_apt",
            (
                f'export PATH="{self.apt_root}/usr/bin:{self.apt_root}/bin:$PATH"\n'
                f'export LD_LIBRARY_PATH="{self.apt_root}/usr/lib/x86_64-linux-gnu:{self.apt_root}/usr/lib:$LD_LIBRARY_PATH"\n'
            ),
        )
        return f"Unpacked {len(debs)} .deb archives into dyno {self.slot} ({', '.join(packages)})"

    def _run_github_heroku_buildpack(self, spec: str, child_env: dict[str, str]) -> str:
        """Download any GitHub Heroku buildpack and run bin/compile <BUILD_DIR> <CACHE_DIR> <ENV_DIR>."""
        parsed = urllib.parse.urlparse(spec)
        branch = None
        if parsed.scheme in ("http", "https") and parsed.hostname in ("github.com", "www.github.com"):
            if parsed.fragment:
                branch = parsed.fragment
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) < 2:
                raise ValueError(f"Invalid GitHub buildpack URL: {spec}")
            owner, repo = parts[0], parts[1].removesuffix(".git")
            if len(parts) >= 4 and parts[2] == "tree":
                branch = "/".join(parts[3:])
        elif re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", spec):
            owner, repo = spec.split("/", 1)
        else:
            raise ValueError(
                f"Unknown buildpack spec '{spec}'. Use a preset ({', '.join(PRESET_CATALOG)}) "
                "or a GitHub URL (https://github.com/owner/buildpack)."
            )

        short_key = f"{owner}/{repo}".lower()
        if short_key in URL_TO_PRESET and not branch:
            preset_key = URL_TO_PRESET[short_key]
            return self._install_single(preset_key, child_env)

        bp_dir = self.cache_dir / "custom_bp" / f"{owner}_{repo}"
        if bp_dir.exists():
            shutil.rmtree(bp_dir)
        bp_dir.mkdir(parents=True, exist_ok=True)

        if not branch:
            api_url = f"https://api.github.com/repos/{owner}/{repo}"
            headers = {"Accept": "application/vnd.github+json", "User-Agent": "MALL-PerDyno-Buildpack/2.0"}
            if self.github_token:
                headers["Authorization"] = f"Bearer {self.github_token}"
            try:
                req = urllib.request.Request(api_url, headers=headers)
                with urllib.request.urlopen(req, timeout=30) as resp:
                    meta = json.loads(resp.read().decode("utf-8"))
                    branch = meta.get("default_branch") or "main"
            except Exception:
                branch = "master"

        archive_url = f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{urllib.parse.quote(branch, safe='/')}"
        archive_path = self.cache_dir / f"bp_{owner}_{repo}.zip"
        try:
            _download_file(archive_url, archive_path, self.github_token)
        except Exception:
            if branch == "master":
                branch = "main"
                archive_url = "https://codeload.github.com/" + f"{owner}/{repo}/zip/refs/heads/main"
                _download_file(archive_url, archive_path, self.github_token)
            else:
                raise

        with zipfile.ZipFile(archive_path) as zf:
            for member in zf.namelist():
                if not member or member.endswith("/"):
                    continue
                item = PurePosixPath(member)
                if len(item.parts) < 2 or ".." in item.parts:
                    continue
                rel = Path(*item.parts[1:])
                target = (bp_dir / rel).resolve()
                if bp_dir.resolve() not in target.parents:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)
        archive_path.unlink(missing_ok=True)

        for script_name in ("detect", "compile", "release"):
            _make_executable(bp_dir / "bin" / script_name)

        compile_script = bp_dir / "bin" / "compile"
        if not compile_script.is_file():
            raise RuntimeError(f"Buildpack {owner}/{repo} does not contain bin/compile.")

        self._populate_env_dir(child_env)
        bp_exec_env = child_env.copy()
        bp_exec_env["STACK"] = bp_exec_env.get("STACK", "heroku-22")

        detect_script = bp_dir / "bin" / "detect"
        if detect_script.is_file():
            det = subprocess.run(
                ["bash", str(detect_script), str(self.project_root)],
                cwd=self.project_root,
                env=bp_exec_env,
                capture_output=True,
                text=True,
                check=False,
            )
            if det.stdout.strip():
                self.log(f"[Dyno {self.slot}] Buildpack {owner}/{repo} detected: {det.stdout.strip()}")

        self.log(f"[Dyno {self.slot}] Compiling Heroku buildpack {owner}/{repo} in isolated dyno directory...")
        proc = subprocess.run(
            [
                "bash",
                str(compile_script),
                str(self.project_root),
                str(self.cache_dir),
                str(self.env_dir),
            ],
            cwd=self.project_root,
            env=bp_exec_env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if proc.stdout:
            for line in proc.stdout.splitlines()[-15:]:
                self.log(f"[BP:{repo}] {line}")
        if proc.returncode != 0:
            err_tail = "\n".join((proc.stderr or proc.stdout or "").splitlines()[-10:])
            raise RuntimeError(f"Buildpack {owner}/{repo} exited with {proc.returncode}: {err_tail}")

        self._source_profile_d(child_env)
        self.apply_base_paths(child_env)
        return f"Compiled GitHub buildpack {owner}/{repo} ({branch}) in dyno {self.slot}"

    def _install_single(self, spec: str, child_env: dict[str, str]) -> str:
        key = spec.strip().lower()
        if key == "ffmpeg":
            return self._install_preset_ffmpeg(child_env)
        if key == "deno":
            return self._install_preset_deno(child_env)
        if key in ("nodejs", "node"):
            return self._install_preset_nodejs(child_env)
        if key in ("golang", "go"):
            return self._install_preset_golang(child_env)
        if key in ("yt-dlp", "ytdlp"):
            return self._install_preset_ytdlp(child_env)
        if key in ("playwright", "chromium"):
            return self._install_preset_playwright(child_env)
        if key == "gcc":
            return self._install_apt_packages(["gcc", "g++", "make", "libc6-dev", "libffi-dev", "libssl-dev"])
        if key == "aria2":
            return self._install_apt_packages(["aria2"])
        if key == "mediainfo":
            return self._install_apt_packages(["mediainfo", "libmediainfo0v5"])
        if key == "megatools":
            return self._install_apt_packages(["megatools"])
        if key == "webp":
            return self._install_apt_packages(["webp", "libwebp-dev"])
        if key == "apt":
            apt_raw = os.getenv(f"APT_PACKAGES_{self.slot}", "")
            pkgs = parse_apt_packages(apt_raw, self.project_root)
            return self._install_apt_packages(pkgs)
        return self._run_github_heroku_buildpack(spec, child_env)

    def install_all(
        self,
        buildpack_specs: list[str],
        apt_packages: list[str],
        child_env: dict[str, str],
    ) -> list[dict[str, str]]:
        """Install all configured buildpacks and APT packages for this dyno slot only."""
        results: list[dict[str, str]] = []
        self.apply_base_paths(child_env)

        for bp_file_name in (".buildpacks", "mall_buildpacks.txt"):
            bp_file = self.project_root / bp_file_name
            if bp_file.is_file():
                try:
                    extra = parse_buildpack_list(bp_file.read_text(encoding="utf-8", errors="ignore"))
                    for item in extra:
                        if item not in buildpack_specs:
                            buildpack_specs.append(item)
                except OSError:
                    pass

        if apt_packages and "apt" not in [b.lower() for b in buildpack_specs]:
            try:
                summary = self._install_apt_packages(apt_packages)
                results.append({"spec": "apt-packages", "status": "ok", "detail": summary})
            except Exception as exc:
                self.log(f"[Dyno {self.slot}] APT install error: {exc}")
                results.append({"spec": "apt-packages", "status": "error", "detail": str(exc)})

        for spec in buildpack_specs:
            try:
                detail = self._install_single(spec, child_env)
                self.log(f"[Dyno {self.slot}] Buildpack '{spec}' -> {detail}")
                results.append({"spec": spec, "status": "ok", "detail": detail})
            except Exception as exc:
                self.log(f"[Dyno {self.slot}] Buildpack '{spec}' failed: {exc}")
                results.append({"spec": spec, "status": "error", "detail": str(exc)})

        self._source_profile_d(child_env)
        self.apply_base_paths(child_env)
        self._save_manifest(results, child_env)
        return results

    def detect_installed_binaries(self, _child_env: dict[str, str] | None = None) -> dict[str, str]:
        """Verify which runtime binaries are installed strictly inside this dyno's isolated directories."""
        dirs = [p for p in self.isolated_bin_dirs() if p.is_dir()]
        probed: dict[str, str] = {}
        for binary in (
            "ffmpeg",
            "ffprobe",
            "deno",
            "node",
            "npm",
            "npx",
            "yarn",
            "pnpm",
            "go",
            "gofmt",
            "yt-dlp",
            "aria2c",
            "mediainfo",
            "cwebp",
            "dwebp",
            "gcc",
            "playwright",
        ):
            for d in dirs:
                candidate = d / binary
                if candidate.is_file():
                    probed[binary] = str(candidate)
                    break
        return probed

    def _save_manifest(self, results: list[dict[str, str]], child_env: dict[str, str]) -> None:
        payload = {
            "slot": self.slot,
            "results": results,
            "binaries": self.detect_installed_binaries(child_env),
        }
        try:
            self.manifest_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError:
            pass

    def load_manifest(self, child_env: dict[str, str] | None = None) -> dict:
        if self.manifest_file.is_file():
            try:
                data = json.loads(self.manifest_file.read_text(encoding="utf-8"))
                data["binaries"] = self.detect_installed_binaries(child_env)
                return data
            except Exception:
                pass
        return {
            "slot": self.slot,
            "results": [],
            "binaries": self.detect_installed_binaries(child_env),
        }
