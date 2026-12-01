#!/usr/bin/env python3
"""MALL: Multi-Repository Heroku Launcher with Main `mall` Web Controller,
Per-Dyno Web Endpoints (`/mall1`..`/mall5`), 1-Key Heroku Auto-Discovery,
`git+https://` Package Auto-Fixer, and Isolated Per-Dyno Buildpack Engine.
"""

from __future__ import annotations

import base64
import html
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import venv
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from buildpack_manager import (
    DynoBuildpackEngine,
    parse_apt_packages,
    parse_buildpack_list,
)
from sanitizer import sanitize_logs, sanitize_text

MAX_SLOTS = 25
SLOTS = tuple(range(1, MAX_SLOTS + 1))


def _read_cgroup_ram_limit_mb(default_mb: float = 512.0) -> float:
    for cg_path in (
        Path("/sys/fs/cgroup/memory.max"),
        Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
    ):
        try:
            if cg_path.is_file():
                raw = cg_path.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    val = int(raw)
                    # Ignore unbounded values (> 64 GB)
                    if 64 * 1024 * 1024 <= val <= 64 * 1024 * 1024 * 1024:
                        return round(val / (1024 * 1024), 1)
        except Exception:
            pass
    return default_mb


def _collect_process_tree_pids(root_pid: int) -> set[int]:
    pids: set[int] = {root_pid}
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return pids
    ppid_map: dict[int, list[int]] = {}
    try:
        for entry in proc_dir.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
                for line in status_text.splitlines():
                    if line.startswith("PPid:"):
                        ppid = int(line.split(":", 1)[1].strip())
                        ppid_map.setdefault(ppid, []).append(pid)
                        break
            except Exception:
                continue
    except Exception:
        return pids
    queue = [root_pid]
    while queue:
        cur = queue.pop()
        for child in ppid_map.get(cur, ()):
            if child not in pids:
                pids.add(child)
                queue.append(child)
    return pids


def get_node_resource_usage(child_pid: int | None, ram_limit_mb: float = 512.0) -> dict[str, float]:
    """Measure live RSS RAM (MB) and CPU % of this container's supervisor + hosted app process tree."""
    target_pids: set[int] = {os.getpid()}
    if child_pid:
        target_pids |= _collect_process_tree_pids(child_pid)

    total_rss_kb = 0
    for pid in target_pids:
        try:
            status_text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="ignore")
            for line in status_text.splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        total_rss_kb += int(parts[1])
                    break
        except Exception:
            continue

    ram_used_mb = round(total_rss_kb / 1024.0, 1)
    if ram_used_mb <= 0.0:
        # Fallback to resource.getrusage if /proc is unavailable
        try:
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            ram_used_mb = round(rss / 1024.0, 1)
        except Exception:
            ram_used_mb = 0.0

    limit_mb = _read_cgroup_ram_limit_mb(ram_limit_mb)
    ram_percent = round(min(100.0, (ram_used_mb / limit_mb) * 100.0), 1) if limit_mb > 0 else 0.0

    cpu_percent = 0.0
    try:
        load1 = os.getloadavg()[0]
        cpus = max(1, os.cpu_count() or 1)
        cpu_percent = round(min(100.0, (load1 / cpus) * 100.0), 1)
    except Exception:
        cpu_percent = 0.0

    return {
        "ram_used_mb": ram_used_mb,
        "ram_limit_mb": limit_mb,
        "ram_percent": ram_percent,
        "cpu_percent": cpu_percent,
    }

MAX_ARCHIVE_BYTES = int(os.getenv("MALL_MAX_ARCHIVE_MB", "250")) * 1024 * 1024
TIMEOUT = 60
STOP_REQUESTED = False


def log(message: str) -> None:
    print(f"[Private-Server] {sanitize_text(message)}", flush=True)


def env_for(slot: int, name: str, default: str = "") -> str:
    return os.getenv(f"{name}_{slot}", default).strip()


def request_json(url: str, token: str | None) -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "MALL-Heroku-Launcher/2.2"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def normalize_github_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/tree/[^\s]+)?", cleaned):
        return f"https://github.com/{cleaned}"
    if cleaned.startswith("github.com/") or cleaned.startswith("www.github.com/"):
        return f"https://{cleaned}"
    return cleaned


def parse_github_url(raw_url: str) -> tuple[str, str, str | None]:
    normalized = normalize_github_url(raw_url)
    parsed = urllib.parse.urlparse(normalized)
    if parsed.scheme not in ("https", "http") or parsed.hostname not in ("github.com", "www.github.com"):
        raise ValueError("Only GitHub repository URLs are supported (https://github.com/owner/repo).")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        raise ValueError("Repository URL must include owner and repository name.")
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    branch = None
    if len(parts) >= 4 and parts[2] in ("tree", "blob"):
        branch = "/".join(parts[3:])
    elif parsed.fragment:
        branch = parsed.fragment.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid GitHub owner/repository name.")
    return owner, repo, branch


class _SafeGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Authorization header when GitHub API redirects to signed codeload/S3 URLs."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            orig_host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
            new_host = (urllib.parse.urlparse(newurl).hostname or "").lower()
            if orig_host != new_host:
                new_req.remove_header("Authorization")
                new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


def download_archive(url: str, destination: Path, token: str | None) -> None:
    headers = {"User-Agent": "Aoi-Private-Server/3.3", "Accept": "application/vnd.github+json"}
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if token and (host == "github.com" or host.endswith(".github.com")):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(_SafeGitHubRedirectHandler())
    total = 0
    with opener.open(request, timeout=TIMEOUT) as response, destination.open("wb") as output:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                raise RuntimeError(
                    f"Repository archive exceeds MALL_MAX_ARCHIVE_MB ({MAX_ARCHIVE_BYTES // 1024 // 1024} MB)."
                )
            output.write(chunk)


def extract_archive(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        members = [name for name in bundle.namelist() if name and not name.endswith("/")]
        if not members:
            raise RuntimeError("Repository archive is empty.")
        # Detect whether all files share a single top-level directory (GitHub zipball style)
        first_parts = {PurePosixPath(m).parts[0] for m in members if PurePosixPath(m).parts}
        strip_top = len(first_parts) == 1 and all(len(PurePosixPath(m).parts) >= 2 for m in members)
        for member in members:
            item = PurePosixPath(member)
            if item.is_absolute() or ".." in item.parts:
                continue
            parts = item.parts[1:] if strip_top else item.parts
            if not parts:
                continue
            relative = Path(*parts)
            target = (destination / relative).resolve()
            if destination.resolve() not in target.parents and target != destination.resolve():
                raise RuntimeError("Unsafe path found in repository archive.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)


def download_fallback_archive(
    fallback_url: str,
    destination: Path,
    raw_repo_url: str,
    log_fn: Callable[[str], None] = log,
) -> None:
    """Download and extract the signed backup repository ZIP from the Aoi platform cache."""
    clean_url = (fallback_url or "").strip()
    if not clean_url:
        raise RuntimeError("Fallback source archive URL is not available.")
    owner, repo, requested_branch = parse_github_url(raw_repo_url)
    if destination.exists():
        shutil.rmtree(destination, ignore_errors=True)
    archive = destination.parent / f"{destination.name}_fallback.zip"
    try:
        log_fn(f"Restoring {owner}/{repo} from verified source cache archive...")
        download_archive(clean_url, archive, token=None)
        extract_archive(archive, destination)
        if not destination.exists() or not any(destination.iterdir()):
            raise RuntimeError("Fallback source archive extracted empty.")
        _ensure_git_metadata(destination, owner, repo, requested_branch or "main")
        log_fn(f"Successfully restored {owner}/{repo} from source cache.")
    finally:
        archive.unlink(missing_ok=True)


def _ensure_git_metadata(destination: Path, owner: str, repo: str, branch: str | None) -> None:
    """Initialize a minimal .git directory if extracted from ZIP so bots using GitPython (`Repo()`) do not crash."""
    if (destination / ".git").exists() or not shutil.which("git"):
        return
    try:
        subprocess.run(["git", "init", "-q"], cwd=destination, check=False, timeout=15)
        subprocess.run(
            ["git", "remote", "add", "origin", f"https://github.com/{owner}/{repo}.git"],
            cwd=destination,
            check=False,
            timeout=10,
        )
        if branch:
            subprocess.run(["git", "checkout", "-B", branch], cwd=destination, check=False, timeout=10)
    except Exception:
        pass


def clone_repo(raw_url: str, destination: Path, token: str | None, log_fn: Callable[[str], None] = log) -> None:
    owner, repo, requested_branch = parse_github_url(raw_url)
    if destination.exists():
        shutil.rmtree(destination)

    # Strategy 1: Native `git clone --depth 1`
    if shutil.which("git"):
        clone_url = (
            f"https://x-access-token:{token}@github.com/{owner}/{repo}.git"
            if token
            else f"https://github.com/{owner}/{repo}.git"
        )
        git_cmd = ["git", "clone", "--depth", "1"]
        if requested_branch:
            git_cmd += ["--branch", requested_branch]
        git_cmd += [clone_url, str(destination)]
        log_fn(f"Cloning {owner}/{repo}" + (f" (branch: {requested_branch})" if requested_branch else " (default branch)"))
        git_env = os.environ.copy()
        git_env["GIT_TERMINAL_PROMPT"] = "0"
        proc = subprocess.run(git_cmd, env=git_env, capture_output=True, text=True, timeout=180, check=False)
        if proc.returncode == 0 and destination.exists() and any(destination.iterdir()):
            if token:
                subprocess.run(
                    ["git", "remote", "set-url", "origin", f"https://github.com/{owner}/{repo}.git"],
                    cwd=destination,
                    check=False,
                )
            log_fn(f"Successfully cloned {owner}/{repo} via git.")
            return
        else:
            err_msg = (proc.stderr or proc.stdout or "").strip()
            if token:
                err_msg = err_msg.replace(token, "***")
                if destination.exists():
                    shutil.rmtree(destination, ignore_errors=True)
                # Retry public git clone without token in case token is expired/invalid
                pub_cmd = ["git", "clone", "--depth", "1"]
                if requested_branch:
                    pub_cmd += ["--branch", requested_branch]
                pub_cmd += [f"https://github.com/{owner}/{repo}.git", str(destination)]
                pub_proc = subprocess.run(pub_cmd, env=git_env, capture_output=True, text=True, timeout=180, check=False)
                if pub_proc.returncode == 0 and destination.exists() and any(destination.iterdir()):
                    log_fn(f"Successfully cloned public repo {owner}/{repo} via git (unauthenticated fallback).")
                    return
            log_fn(f"git clone fallback to ZIP archive ({err_msg[:180]})...")
            if destination.exists():
                shutil.rmtree(destination, ignore_errors=True)

    # Strategy 2: Direct API / codeload archive ZIP download with public unauthenticated fallback
    # Tuple format: (label, archive_url, use_auth_token)
    candidate_urls: list[tuple[str, str, bool]] = []
    if requested_branch:
        q_branch = urllib.parse.quote(requested_branch, safe="/")
        if token:
            candidate_urls.append((requested_branch, f"https://api.github.com/repos/{owner}/{repo}/zipball/{q_branch}", True))
            candidate_urls.append(("default", f"https://api.github.com/repos/{owner}/{repo}/zipball", True))
        # Public codeload URLs MUST NOT send a potentially expired Authorization header
        candidate_urls.append((f"{requested_branch} (public)", f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{q_branch}", False))
        candidate_urls.append((f"{requested_branch} tag (public)", f"https://codeload.github.com/{owner}/{repo}/zip/refs/tags/{q_branch}", False))
    else:
        if token:
            candidate_urls.append(("default", f"https://api.github.com/repos/{owner}/{repo}/zipball", True))
        metadata = None
        try:
            metadata = request_json(f"https://api.github.com/repos/{owner}/{repo}", token)
        except Exception as exc:
            if token:
                try:
                    metadata = request_json(f"https://api.github.com/repos/{owner}/{repo}", None)
                except Exception:
                    log_fn(f"Note: GitHub API lookup skipped ({exc}); trying direct archive download.")
            else:
                log_fn(f"Note: GitHub API lookup skipped ({exc}); trying direct archive download.")
        api_branch = (metadata or {}).get("default_branch")
        if api_branch:
            q_b = urllib.parse.quote(api_branch, safe="/")
            if token:
                candidate_urls.append((api_branch, f"https://api.github.com/repos/{owner}/{repo}/zipball/{q_b}", True))
            candidate_urls.append((f"{api_branch} (public)", f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/{q_b}", False))
        candidate_urls.append(("HEAD (public)", f"https://codeload.github.com/{owner}/{repo}/zip/HEAD", False))
        candidate_urls.append(("main (public)", f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/main", False))
        candidate_urls.append(("master (public)", f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/master", False))

    archive = destination.parent / f"{destination.name}.zip"
    last_err: Exception | None = None
    used_branch = requested_branch or "main"

    for label, archive_url, use_auth in candidate_urls:
        if archive.exists():
            archive.unlink(missing_ok=True)
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        try:
            log_fn(f"Downloading archive for {owner}/{repo} ({label})...")
            download_archive(archive_url, archive, token if use_auth else None)
            extract_archive(archive, destination)
            used_branch = label.replace(" (public)", "")
            last_err = None
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                log_fn(f"GitHub authorization error ({exc.code}) on {label}; trying public/next fallback...")
                if last_err is None:
                    last_err = exc
                continue
            if not (isinstance(last_err, urllib.error.HTTPError) and last_err.code in (401, 403)):
                last_err = exc
            continue
        except Exception as exc:
            if not (isinstance(last_err, urllib.error.HTTPError) and last_err.code in (401, 403)):
                last_err = exc
            continue
        finally:
            archive.unlink(missing_ok=True)

    if last_err is not None or not destination.exists() or not any(destination.iterdir()):
        raise RuntimeError(f"Could not download {owner}/{repo}: {last_err}")

    _ensure_git_metadata(destination, owner, repo, used_branch)
    log_fn(f"Extracted {owner}/{repo} ({used_branch}) successfully.")


def find_requirements(root: Path, slot: int, custom_req: str = "") -> Path | None:
    configured = custom_req or env_for(slot, "REQUIREMENTS_FILE")
    candidates = [root / configured] if configured else []
    candidates += [
        root / "requirements.txt",
        root / "requirements" / "production.txt",
        root / "requirements" / "prod.txt",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _run_logged_command(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    log_fn: Callable[[str], None],
    timeout: int = 600,
) -> int:
    """Run a command while streaming every stdout/stderr line to `log_fn` in real time."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    start_ts = time.time()
    assert proc.stdout is not None
    for line in proc.stdout:
        clean = line.rstrip("\r\n")
        if clean:
            log_fn(clean)
        if time.time() - start_ts > timeout:
            proc.kill()
            raise RuntimeError(f"Command timed out after {timeout}s: {' '.join(cmd)}")
    return proc.wait()


def _git_url_to_zip_url(req_line: str) -> str:
    """Convert `git+https://github.com/owner/repo[@ref][#egg=...]` or
    `pkg @ git+https://github.com/owner/repo[@ref]` to a direct GitHub `.zip` archive URL
    so `pip` can install it without needing the `git` binary or hanging on git clone.
    """
    line = req_line.strip()
    if line.startswith("-e "):
        line = line[3:].strip()

    # Support PEP 508 `pkg_name @ git+https://...`
    pep508_prefix = ""
    m_pep = re.match(r"^([A-Za-z0-9_.\-\[\]]+\s*@\s*)(git\+https?://.*)$", line)
    if m_pep:
        pep508_prefix = m_pep.group(1)
        line = m_pep.group(2).strip()

    m = re.match(
        r"^git\+https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:@([^#\s]+))?(?:#(.*))?$",
        line,
    )
    if not m:
        return req_line.strip().removeprefix("-e ").strip()

    owner, repo, ref, fragment = m.group(1), m.group(2), m.group(3), m.group(4)
    zip_url = (
        f"https://github.com/{owner}/{repo}/archive/{ref}.zip"
        if ref
        else f"https://github.com/{owner}/{repo}/archive/HEAD.zip"
    )
    if fragment:
        zip_url = f"{zip_url}#{fragment}"
    return f"{pep508_prefix}{zip_url}"


def _clean_requirement_line(raw_line: str) -> str:
    """Strip inline comments without breaking `#egg=` or `#subdirectory=` fragments in `git+` URLs."""
    line = raw_line.strip()
    if not line or line.startswith("#"):
        return ""
    if line.startswith("-e ") or line.startswith("--editable "):
        line = re.sub(r"^(?:-e|--editable)\s+", "", line).strip()
    # Only strip `# comment` when preceded by whitespace (preserving URL fragments like `#egg=foo`)
    line = re.split(r"\s+#", line, maxsplit=1)[0].strip()
    return line


def _is_git_requirement(req_line: str) -> bool:
    return req_line.startswith("git+") or "git+http" in req_line or "git+ssh" in req_line


def install_dependencies(
    root: Path,
    venv_dir: Path,
    slot: int,
    extra_env: dict[str, str] | None = None,
    custom_req: str = "",
    log_fn: Callable[[str], None] = log,
    github_token: str | None = None,
) -> Path:
    if venv_dir.exists():
        shutil.rmtree(venv_dir)
    log_fn(f"Creating isolated Python virtual environment for mall{slot}...")
    venv.EnvBuilder(with_pip=True).create(venv_dir)
    python = venv_dir / "bin" / "python"
    pip_env = (extra_env or os.environ).copy()
    pip_env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    pip_env["PYTHONUNBUFFERED"] = "1"
    pip_env["GIT_TERMINAL_PROMPT"] = "0"

    # Inject GITHUB_TOKEN for private git+https://github.com/... packages if configured
    gh_token = (github_token or env_for(slot, "GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN", "")).strip()
    if gh_token:
        pip_env["GIT_CONFIG_COUNT"] = "1"
        pip_env["GIT_CONFIG_KEY_0"] = f"url.https://x-access-token:{gh_token}@github.com/.insteadOf"
        pip_env["GIT_CONFIG_VALUE_0"] = "https://github.com/"

    # Upgrade pip, setuptools, wheel first so both wheels and git/zip source packages build cleanly
    _run_logged_command(
        [str(python), "-m", "pip", "install", "--no-input", "--quiet", "--upgrade", "pip", "setuptools", "wheel"],
        cwd=root,
        env=pip_env,
        log_fn=log_fn,
        timeout=180,
    )

    requirements = find_requirements(root, slot, custom_req=custom_req)
    if requirements:
        has_git = bool(shutil.which("git", path=pip_env.get("PATH")))
        raw_lines = requirements.read_text(encoding="utf-8", errors="ignore").splitlines()
        cleaned_lines: list[str] = []
        for rline in raw_lines:
            c = _clean_requirement_line(rline)
            if not c or c.startswith("-"):
                continue
            if _is_git_requirement(c) and not has_git:
                converted = _git_url_to_zip_url(c)
                log_fn(f"git binary not found; rewrote '{c}' -> '{converted}'")
                c = converted
            cleaned_lines.append(c)

        patched_req = root / ".mall_requirements_patched.txt"
        patched_req.write_text("\n".join(cleaned_lines) + "\n", encoding="utf-8")

        log_fn(f"Installing dependencies from {requirements.relative_to(root)} (preferring binary wheels)...")
        rc = _run_logged_command(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--no-input",
                "--prefer-binary",
                "-r",
                str(patched_req),
            ],
            cwd=root,
            env=pip_env,
            log_fn=log_fn,
            timeout=600,
        )
        if rc != 0:
            log_fn(
                f"Batch pip install returned code {rc}; retrying requirements one-by-one with git+URL -> ZIP fallback..."
            )
            for pkg in cleaned_lines:
                sub_rc = _run_logged_command(
                    [str(python), "-m", "pip", "install", "--no-input", "--prefer-binary", pkg],
                    cwd=root,
                    env=pip_env,
                    log_fn=log_fn,
                    timeout=240,
                )
                if sub_rc != 0 and _is_git_requirement(pkg):
                    zip_pkg = _git_url_to_zip_url(pkg)
                    log_fn(f"Retrying git requirement '{pkg}' via direct GitHub ZIP archive: {zip_pkg}")
                    sub_rc = _run_logged_command(
                        [str(python), "-m", "pip", "install", "--no-input", "--prefer-binary", zip_pkg],
                        cwd=root,
                        env=pip_env,
                        log_fn=log_fn,
                        timeout=240,
                    )
                    if sub_rc != 0:
                        log_fn(f"Retrying '{zip_pkg}' with --no-build-isolation...")
                        sub_rc = _run_logged_command(
                            [str(python), "-m", "pip", "install", "--no-input", "--no-build-isolation", zip_pkg],
                            cwd=root,
                            env=pip_env,
                            log_fn=log_fn,
                            timeout=240,
                        )
                elif sub_rc != 0:
                    log_fn(f"Retrying '{pkg}' with --no-build-isolation...")
                    sub_rc = _run_logged_command(
                        [str(python), "-m", "pip", "install", "--no-input", "--no-build-isolation", pkg],
                        cwd=root,
                        env=pip_env,
                        log_fn=log_fn,
                        timeout=240,
                    )
                if sub_rc != 0:
                    log_fn(f"Warning: package '{pkg}' failed to install (code {sub_rc}); continuing.")
        patched_req.unlink(missing_ok=True)
    elif (root / "pyproject.toml").is_file() or (root / "setup.py").is_file():
        log_fn("No requirements file found; installing repository package...")
        _run_logged_command(
            [str(python), "-m", "pip", "install", "--no-input", "--prefer-binary", "."],
            cwd=root,
            env=pip_env,
            log_fn=log_fn,
            timeout=300,
        )
    else:
        log_fn("No requirements file or installable project metadata found; continuing without extra packages.")
    return python


def find_start_file(root: Path, slot: int, custom_file: str = "") -> Path:
    configured = custom_file or env_for(slot, "START_FILE")
    if configured:
        candidate = (root / configured).resolve()
        if root.resolve() not in candidate.parents or not candidate.is_file():
            raise RuntimeError(f"START_FILE_{slot} must point to a file inside the cloned repository.")
        return candidate

    preferred = ("main.py", "bot.py", "app.py", "run.py", "start.py", "__main__.py")
    for filename in preferred:
        candidate = root / filename
        if candidate.is_file():
            return candidate

    pkg_mains: list[Path] = []
    for path in root.glob("*/__main__.py"):
        if path.parent.name not in {".git", "__pycache__", ".venv", "venv", "tests", "test"}:
            pkg_mains.append(path)
    if len(pkg_mains) == 1:
        return pkg_mains[0]

    matches: list[Path] = []
    for path in root.rglob("*.py"):
        relative = path.relative_to(root)
        if any(part in {".git", "__pycache__", ".venv", "venv", "tests", "test"} for part in relative.parts):
            continue
        if len(relative.parts) <= 3 and path.name in preferred:
            matches.append(path)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        for m in matches:
            if m.name in ("main.py", "bot.py", "__main__.py") and len(m.relative_to(root).parts) == 2:
                return m
        return matches[0]
    raise RuntimeError(f"No startup Python file found. Set START_FILE_{slot} or START_COMMAND_{slot}.")



def detect_project_runtimes(
    root: Path,
    slot: int,
    custom_cmd: str = "",
    custom_file: str = "",
    custom_req: str = "",
) -> dict[str, Any]:
    """Detect Python, Node.js/JS/TS, and Go runtimes needed by a repository."""
    cmd = (custom_cmd or env_for(slot, "START_COMMAND")).strip()
    start_file = (custom_file or env_for(slot, "START_FILE")).strip().lower()
    cmd_first = shlex.split(cmd)[0].lower() if cmd else ""
    cmd_base = Path(cmd_first).name if cmd_first else ""

    has_req = find_requirements(root, slot, custom_req=custom_req) is not None
    has_pyproject = (root / "pyproject.toml").is_file() or (root / "setup.py").is_file()
    has_pkg_json = (root / "package.json").is_file()
    has_go_mod = (root / "go.mod").is_file()

    root_py = any(root.glob("*.py"))
    root_js = any((root / f).is_file() for f in ("index.js", "bot.js", "main.js", "app.js", "server.js", "index.mjs", "index.ts", "bot.ts"))
    root_go = any(root.glob("*.go")) or any(root.glob("cmd/*/main.go"))

    has_python = (
        has_req
        or has_pyproject
        or start_file.endswith(".py")
        or cmd_base in ("python", "python3", "uvicorn", "gunicorn", "flask", "celery", "pytest")
    )
    has_nodejs = (
        has_pkg_json
        or start_file.endswith((".js", ".mjs", ".cjs", ".ts", ".mts"))
        or cmd_base in ("node", "npm", "npx", "yarn", "pnpm", "tsx", "ts-node", "bun")
    )
    has_golang = (
        has_go_mod
        or start_file.endswith(".go")
        or cmd_base == "go"
    )

    if not has_python and not has_nodejs and not has_golang:
        if root_go and not root_py and not root_js:
            has_golang = True
        elif root_js and not root_py:
            has_nodejs = True
        elif root_py:
            has_python = True
        else:
            has_python = True

    # Decide primary runtime for automatic start command selection
    if start_file.endswith(".go") or cmd_base == "go":
        primary = "golang"
    elif start_file.endswith((".js", ".mjs", ".cjs", ".ts", ".mts")) or cmd_base in ("node", "npm", "npx", "yarn", "pnpm", "tsx", "ts-node"):
        primary = "nodejs"
    elif start_file.endswith(".py") or cmd_base in ("python", "python3", "uvicorn", "gunicorn", "flask"):
        primary = "python"
    elif has_golang and not has_python and not has_nodejs:
        primary = "golang"
    elif has_nodejs and not has_python:
        primary = "nodejs"
    elif has_python:
        primary = "python"
    elif has_nodejs:
        primary = "nodejs"
    else:
        primary = "golang"

    return {
        "python": has_python,
        "nodejs": has_nodejs,
        "golang": has_golang,
        "primary": primary,
    }


def install_node_dependencies(
    root: Path,
    child_env: dict[str, str],
    log_fn: Callable[[str], None] = log,
) -> None:
    """Install Node.js dependencies (npm/yarn/pnpm) and run build script if present."""
    pkg_json_path = root / "package.json"
    if not pkg_json_path.is_file():
        return

    path_env = child_env.get("PATH")
    npm_bin = shutil.which("npm", path=path_env)
    yarn_bin = shutil.which("yarn", path=path_env)
    pnpm_bin = shutil.which("pnpm", path=path_env)

    if (root / "pnpm-lock.yaml").is_file() and pnpm_bin:
        log_fn("Installing Node.js dependencies via pnpm...")
        rc = _run_logged_command([pnpm_bin, "install"], cwd=root, env=child_env, log_fn=log_fn, timeout=600)
    elif (root / "yarn.lock").is_file() and yarn_bin:
        log_fn("Installing Node.js dependencies via yarn...")
        rc = _run_logged_command([yarn_bin, "install"], cwd=root, env=child_env, log_fn=log_fn, timeout=600)
    elif npm_bin:
        log_fn("Installing Node.js dependencies via npm install...")
        rc = _run_logged_command(
            [npm_bin, "install", "--no-audit", "--no-fund"],
            cwd=root,
            env=child_env,
            log_fn=log_fn,
            timeout=600,
        )
    else:
        log_fn("Warning: npm binary not found in PATH; skipping Node.js package install.")
        return

    if rc != 0:
        log_fn(f"Warning: Node.js dependency install exited with code {rc}; continuing.")

    if child_env.get("MALL_SKIP_BUILD", "").strip() == "1":
        return

    try:
        pkg = json.loads(pkg_json_path.read_text(encoding="utf-8", errors="ignore"))
        scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
        if isinstance(scripts, dict) and scripts.get("build") and npm_bin:
            start_script = str(scripts.get("start") or "")
            if "npm run build" not in start_script and "tsc" not in start_script:
                log_fn("Found build script in package.json; running npm run build...")
                b_rc = _run_logged_command(
                    [npm_bin, "run", "build"],
                    cwd=root,
                    env=child_env,
                    log_fn=log_fn,
                    timeout=300,
                )
                if b_rc != 0:
                    log_fn(f"Warning: npm run build exited with code {b_rc}; continuing.")
    except Exception:
        pass


def install_go_dependencies_and_build(
    root: Path,
    slot: int,
    child_env: dict[str, str],
    custom_file: str = "",
    custom_cmd: str = "",
    log_fn: Callable[[str], None] = log,
) -> Path | None:
    """Download Go modules and compile the Go project into `.mall_go_app`."""
    go_bin = shutil.which("go", path=child_env.get("PATH"))
    if not go_bin:
        raise RuntimeError("Go toolchain binary not found in PATH. Enable the 'golang' buildpack.")

    if (root / "go.mod").is_file():
        log_fn("Downloading Go modules (go mod download)...")
        rc = _run_logged_command([go_bin, "mod", "download"], cwd=root, env=child_env, log_fn=log_fn, timeout=300)
        if rc != 0:
            log_fn(f"Warning: go mod download returned code {rc}; continuing to build.")

    # If user supplied a custom non-go start command (e.g. a Makefile/bash build script), skip auto-compile
    configured_cmd = (custom_cmd or env_for(slot, "START_COMMAND")).strip()
    if configured_cmd and not configured_cmd.startswith("go "):
        return None

    configured_file = (custom_file or env_for(slot, "START_FILE")).strip()
    target = "."
    if configured_file and configured_file.endswith(".go"):
        candidate = (root / configured_file).resolve()
        if root.resolve() not in candidate.parents or not candidate.is_file():
            raise RuntimeError(f"START_FILE_{slot} must point to a valid .go file inside the repository.")
        target = str(candidate.relative_to(root))
    elif not any(root.glob("*.go")):
        cmd_mains = sorted(root.glob("cmd/*/main.go"))
        if cmd_mains:
            target = "./" + cmd_mains[0].parent.relative_to(root).as_posix()
        else:
            all_mains = [
                p for p in root.rglob("main.go")
                if not any(part in {".git", "vendor", "node_modules"} for part in p.relative_to(root).parts)
            ]
            if all_mains:
                target = "./" + all_mains[0].parent.relative_to(root).as_posix()

    out_bin = root / ".mall_go_app"
    log_fn(f"Compiling Go application ({target}) -> .mall_go_app ...")
    build_rc = _run_logged_command(
        [go_bin, "build", "-o", str(out_bin), target],
        cwd=root,
        env=child_env,
        log_fn=log_fn,
        timeout=420,
    )
    if build_rc != 0 or not out_bin.is_file():
        raise RuntimeError(f"Go build failed with exit code {build_rc} (target: {target}).")
    out_bin.chmod(0o755)
    log_fn("Go binary compiled successfully.")
    return out_bin


def find_node_start_command(
    root: Path,
    slot: int,
    child_env: dict[str, str],
    custom_file: str = "",
) -> list[str] | None:
    """Resolve the startup command for a Node.js / JS / TS project."""
    path_env = child_env.get("PATH")
    node_bin = shutil.which("node", path=path_env) or "node"
    npm_bin = shutil.which("npm", path=path_env) or "npm"
    npx_bin = shutil.which("npx", path=path_env) or "npx"

    configured = (custom_file or env_for(slot, "START_FILE")).strip()
    if configured:
        candidate = (root / configured).resolve()
        if root.resolve() not in candidate.parents or not candidate.is_file():
            raise RuntimeError(f"START_FILE_{slot} must point to a file inside the cloned repository.")
        if configured.lower().endswith((".ts", ".mts")):
            return [npx_bin, "tsx", str(candidate)]
        return [node_bin, str(candidate)]

    pkg_json_path = root / "package.json"
    if pkg_json_path.is_file():
        try:
            pkg = json.loads(pkg_json_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(pkg, dict):
                scripts = pkg.get("scripts")
                if isinstance(scripts, dict) and str(scripts.get("start") or "").strip():
                    return [npm_bin, "start"]
                main_entry = str(pkg.get("main") or "").strip()
                if main_entry and (root / main_entry).is_file():
                    return [node_bin, str(root / main_entry)]
        except Exception:
            pass

    for rel in ("index.js", "bot.js", "main.js", "app.js", "server.js", "index.mjs", "dist/index.js", "src/index.js", "src/bot.js"):
        cand = root / rel
        if cand.is_file():
            return [node_bin, str(cand)]

    for rel_ts in ("index.ts", "bot.ts", "main.ts", "src/index.ts", "src/bot.ts"):
        cand = root / rel_ts
        if cand.is_file():
            return [npx_bin, "tsx", str(cand)]

    return None


def _resolve_cmd_parts(parts: list[str], python: Path | None, child_env: dict[str, str] | None = None) -> list[str]:
    if not parts:
        return parts
    cmd_name = Path(parts[0]).name
    if cmd_name in ("python", "python3"):
        parts[0] = str(python) if (python and python.is_file()) else sys.executable
    elif not Path(parts[0]).is_absolute():
        if python and (python.parent / parts[0]).exists():
            parts[0] = str(python.parent / parts[0])
        elif child_env:
            resolved = shutil.which(parts[0], path=child_env.get("PATH"))
            if resolved:
                parts[0] = resolved
    return parts


def build_command(
    root: Path,
    python: Path | None,
    slot: int,
    custom_cmd: str = "",
    custom_file: str = "",
    primary_runtime: str = "python",
    go_binary: Path | None = None,
    child_env: dict[str, str] | None = None,
) -> list[str]:
    custom = (custom_cmd or env_for(slot, "START_COMMAND")).strip()
    if custom:
        if any(op in custom for op in ("&&", "||", ";", "|")):
            return ["bash", "-lc", custom]
        parts = shlex.split(custom)
        if not parts:
            raise RuntimeError(f"START_COMMAND_{slot} is empty.")
        return _resolve_cmd_parts(parts, python, child_env)

    procfile = root / "Procfile"
    if procfile.is_file() and not custom_file and not env_for(slot, "START_FILE"):
        try:
            for line in procfile.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or ":" not in line:
                    continue
                ptype, pcmd = line.split(":", 1)
                ptype = ptype.strip().lower()
                pcmd = pcmd.strip()
                if ptype in ("worker", "bot", "main", "app", "web") and pcmd:
                    if any(op in pcmd for op in ("&&", "||", ";", "|")):
                        return ["bash", "-lc", pcmd]
                    parts = shlex.split(pcmd)
                    if parts:
                        return _resolve_cmd_parts(parts, python, child_env)
        except Exception:
            pass

    if primary_runtime == "golang":
        if go_binary and go_binary.is_file():
            return [str(go_binary)]
        fallback_bin = root / ".mall_go_app"
        if fallback_bin.is_file():
            return [str(fallback_bin)]

    if primary_runtime == "nodejs":
        node_cmd = find_node_start_command(root, slot, child_env or os.environ.copy(), custom_file=custom_file)
        if node_cmd:
            return node_cmd

    if python is None or not python.is_file():
        python = Path(sys.executable)

    try:
        start_file = find_start_file(root, slot, custom_file=custom_file)
        if start_file.name == "__main__.py" and start_file.parent != root:
            pkg_name = start_file.parent.relative_to(root).as_posix().replace("/", ".")
            return [str(python), "-m", pkg_name]
        return [str(python), str(start_file)]
    except RuntimeError:
        # Cross-runtime fallback in case primary detection differed
        node_cmd = find_node_start_command(root, slot, child_env or os.environ.copy(), custom_file=custom_file)
        if node_cmd:
            return node_cmd
        fallback_bin = root / ".mall_go_app"
        if fallback_bin.is_file():
            return [str(fallback_bin)]
        raise RuntimeError(
            f"No startup Python, Node.js, or Go entry file found. Set START_FILE_{slot} or START_COMMAND_{slot}."
        )


def stop_child(signum, _frame) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True
    log(f"Received signal {signum}; stopping child process")


def _is_port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def discover_heroku_app_from_key(api_key: str, preferred_app: str = "", host_hint: str = "") -> dict[str, Any]:
    """Use ONLY `HEROKU_API_KEY` to auto-discover the Heroku app name, ID, and exact `web_url`."""
    if not api_key:
        return {}
    headers = {
        "Accept": "application/vnd.heroku+json; version=3",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "MALL-Heroku-AutoDiscovery/2.2",
    }
    try:
        if preferred_app:
            req = urllib.request.Request(f"https://api.heroku.com/apps/{preferred_app}", headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                app = json.loads(resp.read().decode("utf-8"))
                return {
                    "id": app.get("id", ""),
                    "name": app.get("name", ""),
                    "web_url": (app.get("web_url") or "").rstrip("/"),
                }
    except Exception:
        pass

    try:
        req = urllib.request.Request("https://api.heroku.com/apps", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            apps = json.loads(resp.read().decode("utf-8"))
        if not isinstance(apps, list) or not apps:
            return {}

        host_clean = (host_hint or "").split(":")[0].strip().lower()
        if host_clean:
            for a in apps:
                wurl = (a.get("web_url") or "").lower()
                if host_clean in wurl or (a.get("name") or "").lower() == host_clean.replace(".herokuapp.com", ""):
                    return {
                        "id": a.get("id", ""),
                        "name": a.get("name", ""),
                        "web_url": (a.get("web_url") or "").rstrip("/"),
                        "all_apps": [x.get("name") for x in apps if x.get("name")],
                    }

        local_repos = {os.getenv(f"REPO_{s}", "").strip() for s in SLOTS if os.getenv(f"REPO_{s}", "").strip()}
        if local_repos and len(apps) > 1:
            for a in apps[:15]:
                app_name = a.get("name")
                if not app_name:
                    continue
                try:
                    creq = urllib.request.Request(f"https://api.heroku.com/apps/{app_name}/config-vars", headers=headers)
                    with urllib.request.urlopen(creq, timeout=8) as cresp:
                        cvars = json.loads(cresp.read().decode("utf-8"))
                    remote_repos = {str(cvars.get(f"REPO_{s}", "")).strip() for s in SLOTS}
                    if local_repos & remote_repos:
                        return {
                            "id": a.get("id", ""),
                            "name": app_name,
                            "web_url": (a.get("web_url") or "").rstrip("/"),
                            "all_apps": [x.get("name") for x in apps if x.get("name")],
                        }
                except Exception:
                    continue

        apps_sorted = sorted(apps, key=lambda x: x.get("updated_at") or "", reverse=True)
        chosen = apps_sorted[0]
        return {
            "id": chosen.get("id", ""),
            "name": chosen.get("name", ""),
            "web_url": (chosen.get("web_url") or "").rstrip("/"),
            "all_apps": [x.get("name") for x in apps_sorted if x.get("name")],
        }
    except Exception:
        return {}


def _detect_master_url() -> str:
    explicit = os.getenv("MALL_MASTER_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    domain = os.getenv("HEROKU_APP_DEFAULT_DOMAIN_NAME", "").strip()
    if domain:
        return f"https://{domain}".rstrip("/")
    api_key = os.getenv("HEROKU_API_KEY", "").strip()
    app_name = os.getenv("HEROKU_APP_NAME", "").strip()
    if api_key:
        info = discover_heroku_app_from_key(api_key, preferred_app=app_name)
        if info.get("web_url"):
            return info["web_url"]
    if app_name:
        return f"https://{app_name}.herokuapp.com"
    return ""


class DynoSlotSupervisor:
    """Manages a single dyno slot (`mall1`..`mall5`)."""

    def __init__(self, slot: int) -> None:
        self.slot = slot
        self.base = Path(tempfile.gettempdir()) / "mall"
        self.root = self.base / f"project{slot}"
        self.venv_dir = self.base / f"venv{slot}"
        self.base.mkdir(parents=True, exist_ok=True)

        self.token = env_for(slot, "GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN", "").strip() or None
        self.fallback_archive_url = env_for(slot, "FALLBACK_ARCHIVE_URL")
        self.repo_url = env_for(slot, "REPO")
        self.start_command = env_for(slot, "START_COMMAND")
        self.start_file = env_for(slot, "START_FILE")
        self.requirements_file = env_for(slot, "REQUIREMENTS_FILE")
        self.child_web_port = int(env_for(slot, "WEB_PORT") or (10000 + slot))
        self.fallback_web_port = 12000 + slot
        self.buildpacks = parse_buildpack_list(env_for(slot, "BUILDPACKS"))
        self.apt_packages = parse_apt_packages(env_for(slot, "APT_PACKAGES"))

        self.custom_env: dict[str, str] = {}
        raw_env_json = env_for(slot, "ENV_JSON")
        if raw_env_json:
            try:
                parsed = json.loads(raw_env_json)
                if isinstance(parsed, dict):
                    self.custom_env = {str(k): str(v) for k, v in parsed.items()}
            except Exception:
                pass

        self.auto_deploy: bool = False
        self.current_commit_sha: str = ""
        self._watch_etag: str = ""
        self.manual_stop: bool = False
        self._crash_count: int = 0
        self._setup_lock = threading.Lock()
        self.state = "initializing"
        self.child: subprocess.Popen | None = None
        self.child_started_at: float | None = None
        self.logs: list[str] = []
        self.cmd_results: list[dict[str, Any]] = []
        self.http_responses: list[dict[str, Any]] = []
        self.lock = threading.RLock()

        self.bp_engine = DynoBuildpackEngine(
            slot=self.slot,
            base_dir=self.base,
            project_root=self.root,
            venv_dir=self.venv_dir,
            log_fn=self.append_log,
            github_token=self.token,
        )
        self.bp_manifest: dict[str, Any] = {"slot": slot, "results": [], "binaries": {}}
        self.master_url = _detect_master_url()
        self.fetch_config_from_master()

    def apply_config_dict(self, cfg: dict[str, Any]) -> None:
        if not isinstance(cfg, dict):
            return
        if "repo" in cfg:
            self.repo_url = str(cfg["repo"]).strip()
        if "github_token" in cfg:
            tok = str(cfg["github_token"]).strip()
            self.token = tok or env_for(self.slot, "GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN", "").strip() or None
            self.bp_engine.github_token = self.token
        if cfg.get("fallback_archive_url") or cfg.get("fallbackArchiveUrl"):
            self.fallback_archive_url = str(
                cfg.get("fallback_archive_url") or cfg.get("fallbackArchiveUrl") or ""
            ).strip()
        if "start_command" in cfg:
            self.start_command = str(cfg["start_command"]).strip()
        if "start_file" in cfg:
            self.start_file = str(cfg["start_file"]).strip()
        if "requirements_file" in cfg:
            self.requirements_file = str(cfg["requirements_file"]).strip()
        if "web_port" in cfg and str(cfg["web_port"]).isdigit():
            self.child_web_port = int(cfg["web_port"])
        if "buildpacks" in cfg and isinstance(cfg["buildpacks"], list):
            self.buildpacks = [str(x) for x in cfg["buildpacks"]]
        if "apt_packages" in cfg and isinstance(cfg["apt_packages"], list):
            self.apt_packages = [str(x) for x in cfg["apt_packages"]]
        if "custom_env" in cfg and isinstance(cfg["custom_env"], dict):
            self.custom_env = {str(k): str(v) for k, v in cfg["custom_env"].items()}
        if "auto_deploy" in cfg:
            self.auto_deploy = bool(cfg["auto_deploy"])

    def fetch_config_from_master(self, force_refresh: bool = False) -> bool:
        if not self.master_url:
            self.master_url = _detect_master_url()
        if not self.master_url:
            return False
        qs = "?refresh=1" if force_refresh else ""
        url = f"{self.master_url}/api/internal/config/{self.slot}{qs}"
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": f"Private-Server-Node-{self.slot}/3.3"})
                with urllib.request.urlopen(req, timeout=22) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if data.get("ok") and isinstance(data.get("config"), dict):
                    cfg = data["config"]
                    if cfg.get("repo"):
                        self.apply_config_dict(cfg)
                        self.append_log(
                            "Refreshed live node configuration & GitHub token from controller."
                            if force_refresh
                            else "Loaded live node configuration from Private Server controller."
                        )
                        return True
            except Exception:
                time.sleep(1.5)
        return False

    def _read_local_git_sha(self) -> str:
        if not (self.root / ".git").exists() or not shutil.which("git"):
            return ""
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.root,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0:
                sha = (proc.stdout or "").strip()
                if re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                    return sha
        except Exception:
            pass
        return ""

    def _fetch_remote_head_commit(self) -> tuple[str, str, bool]:
        """Return `(sha, message, not_modified)` for the configured repo/branch using ETag caching."""
        if not self.repo_url:
            return "", "", False
        owner, repo, branch = parse_github_url(self.repo_url)
        ref = urllib.parse.quote(branch, safe="/") if branch else "HEAD"
        api_url = f"https://api.github.com/repos/{owner}/{repo}/commits/{ref}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Aoi-Private-Server-AutoDeploy/3.3",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self._watch_etag:
            headers["If-None-Match"] = self._watch_etag
        req = urllib.request.Request(api_url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                etag = resp.headers.get("ETag", "").strip()
                if etag:
                    self._watch_etag = etag
                data = json.loads(resp.read().decode("utf-8"))
                sha = str(data.get("sha") or "").strip()
                msg = str((data.get("commit") or {}).get("message") or "").splitlines()[0].strip()[:120]
                return sha, msg, False
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return self.current_commit_sha, "", True
            if exc.code in (401, 403):
                # Token likely expired (GitHub App 8h TTL) -> refresh silently from controller
                self.fetch_config_from_master(force_refresh=True)
            raise

    def append_log(self, msg: str) -> None:
        clean_msg = sanitize_text(msg)
        line = f"[private-server-node-{self.slot}] {clean_msg}"
        print(line, flush=True)
        with self.lock:
            self.logs.append(line)
            if len(self.logs) > 350:
                del self.logs[:-350]

    def build_isolated_env(self) -> dict[str, str]:
        child_env = os.environ.copy()
        child_env.update(self.custom_env)
        child_env["PYTHONUNBUFFERED"] = "1"
        child_env["MALL_SLOT"] = str(self.slot)
        child_env["MALL_DYNO_NAME"] = f"mall{self.slot}"
        child_env["MALL_PROJECT_DIR"] = str(self.root)
        child_env["PORT"] = str(self.child_web_port)
        child_env["WEB_PORT"] = str(self.child_web_port)
        child_env["PYTHONPATH"] = str(self.root) + os.pathsep + child_env.get("PYTHONPATH", "")
        self.bp_engine.apply_base_paths(child_env)
        self.bp_engine._source_profile_d(child_env)
        self.bp_engine.apply_base_paths(child_env)
        if (self.venv_dir / "bin").is_dir():
            child_env["PATH"] = f"{self.venv_dir / 'bin'}{os.pathsep}{child_env.get('PATH', '')}"
        limit_mb = _read_cgroup_ram_limit_mb()
        child_env.setdefault("GOMEMLIMIT", "850MiB" if limit_mb >= 900 else "400MiB")
        return child_env

    def start_fallback_web_server(self) -> None:
        sup = self

        class FallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/health":
                    payload = json.dumps(
                        {
                            "ok": True,
                            "dyno": f"mall{sup.slot}",
                            "state": sup.state,
                            "pid": sup.child.pid if (sup.child and sup.child.poll() is None) else None,
                            "repo": sup.repo_url,
                            "child_web_port": sup.child_web_port,
                            "child_web_listening": _is_port_open(sup.child_web_port),
                            "buildpacks": sup.buildpacks,
                            "binaries": sup.bp_manifest.get("binaries", {}),
                            "logs": sup.logs[-80:],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                bins = sup.bp_manifest.get("binaries", {})
                bin_html = (
                    ", ".join(f"<code>{html.escape(k)}</code>" for k in bins)
                    if bins
                    else "Standard Python venv"
                )
                logs_tail = html.escape("\n".join(sup.logs[-80:]) or f"Initializing mall{sup.slot}...")
                body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Private Server #{sup.slot}</title>
<style>
body{{background:#0b0f19;color:#f8fafc;font-family:system-ui,sans-serif;padding:20px;margin:0}}
.box{{max-width:920px;margin:0 auto;background:#131b2e;border:1px solid #1e293b;border-radius:14px;padding:20px}}
code{{background:#090d16;padding:3px 7px;border-radius:5px;color:#a5b4fc;word-break:break-all}}
pre{{background:#060911;padding:14px;border-radius:10px;overflow-x:auto;font-size:12px;color:#cbd5e1;white-space:pre-wrap;word-break:break-word}}
</style></head><body>
<div class="box">
  <h2 style="margin-top:0">Aoi Private Server <code>Node #{sup.slot}</code></h2>
  <p>Status: <strong>{html.escape(sup.state.upper())}</strong> &bull;
     Repo: <code>{html.escape(sup.repo_url or 'Unconfigured')}</code> &bull;
     Internal Port: <code>{sup.child_web_port}</code></p>
  <p>Active Per-Dyno Buildpack Binaries: {bin_html}</p>
  
  <h4>Live Private Server Output</h4>
  <pre>{logs_tail}</pre>
</div></body></html>""".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def _serve() -> None:
            try:
                srv = ThreadingHTTPServer(("127.0.0.1", self.fallback_web_port), FallbackHandler)
                srv.serve_forever()
            except OSError:
                pass

        threading.Thread(target=_serve, daemon=True).start()

    def stop_child_process(self) -> None:
        with self.lock:
            proc = self.child
            if proc and proc.poll() is None:
                self.append_log("Stopping running child process...")
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            self.child = None
            self.child_started_at = None

    def setup_and_launch(self, full_rebuild: bool = True) -> bool:
        with self._setup_lock:
            return self._setup_and_launch_locked(full_rebuild=full_rebuild)

    def _setup_and_launch_locked(self, full_rebuild: bool = True) -> bool:
        self.manual_stop = False
        self.stop_child_process()
        self.fetch_config_from_master(force_refresh=False)
        if not self.repo_url:
            for _ in range(3):
                time.sleep(3.5)
                if self.fetch_config_from_master(force_refresh=True) and self.repo_url:
                    break
        if not self.repo_url:
            self.state = "unconfigured"
            self.append_log(f"REPO_{self.slot} is not set. Configure it in the MALL Web Dashboard or Config Vars.")
            return False

        try:
            if full_rebuild or not self.root.exists() or not any(self.root.iterdir()):
                self.state = "cloning"
                # Proactively refresh expiring GitHub App user tokens (`ghu_`) before cloning on dyno boot
                if not self.token or str(self.token).startswith("ghu_"):
                    self.fetch_config_from_master(force_refresh=True)
                try:
                    clone_repo(self.repo_url, self.root, self.token, log_fn=self.append_log)
                except Exception as clone_exc:
                    self.append_log(
                        f"Clone failed ({clone_exc}); requesting fresh GitHub token from controller and retrying..."
                    )
                    self.fetch_config_from_master(force_refresh=True)
                    try:
                        clone_repo(self.repo_url, self.root, self.token, log_fn=self.append_log)
                    except Exception as retry_exc:
                        if self.fallback_archive_url:
                            self.append_log(
                                f"GitHub clone still failed ({retry_exc}); falling back to cached source archive..."
                            )
                            download_fallback_archive(
                                self.fallback_archive_url,
                                self.root,
                                self.repo_url,
                                log_fn=self.append_log,
                            )
                        else:
                            raise
                local_sha = self._read_local_git_sha()
                if local_sha:
                    self.current_commit_sha = local_sha
                    self._watch_etag = ""

            child_env = self.build_isolated_env()

            runtimes = detect_project_runtimes(
                self.root,
                self.slot,
                custom_cmd=self.start_command,
                custom_file=self.start_file,
                custom_req=self.requirements_file,
            )
            active_rt = [k for k in ("python", "nodejs", "golang") if runtimes[k]]
            self.append_log(
                f"Detected runtime(s) for mall{self.slot}: {', '.join(active_rt)} (primary={runtimes['primary']})"
            )

            effective_bps = list(self.buildpacks)
            lower_bps = {b.lower() for b in effective_bps}
            if runtimes["nodejs"] and not (lower_bps & {"nodejs", "node"}):
                effective_bps.append("nodejs")
                lower_bps.add("nodejs")
            if runtimes["golang"] and not (lower_bps & {"golang", "go"}):
                effective_bps.append("golang")
                lower_bps.add("golang")

            if (
                effective_bps
                or self.apt_packages
                or (self.root / "Aptfile").is_file()
                or (self.root / ".buildpacks").is_file()
            ):
                self.state = "installing_buildpacks"
                self.append_log(
                    f"Running isolated Per-Dyno Buildpack Engine for mall{self.slot}: "
                    f"buildpacks={effective_bps}, apt={self.apt_packages}"
                )
                self.bp_engine.install_all(effective_bps, list(self.apt_packages), child_env)
                self.bp_manifest = self.bp_engine.load_manifest(child_env)

            python: Path | None = None
            if runtimes["python"]:
                if full_rebuild or not (self.venv_dir / "bin" / "python").is_file():
                    self.state = "installing_deps"
                    python = install_dependencies(
                        self.root,
                        self.venv_dir,
                        self.slot,
                        extra_env=child_env,
                        custom_req=self.requirements_file,
                        log_fn=self.append_log,
                        github_token=self.token,
                    )
                else:
                    python = self.venv_dir / "bin" / "python"
            elif (self.venv_dir / "bin" / "python").is_file():
                python = self.venv_dir / "bin" / "python"

            child_env = self.build_isolated_env()

            if runtimes["nodejs"] and (full_rebuild or not (self.root / "node_modules").is_dir()):
                self.state = "installing_deps"
                install_node_dependencies(self.root, child_env, log_fn=self.append_log)

            go_binary: Path | None = None
            if runtimes["golang"]:
                if full_rebuild or not (self.root / ".mall_go_app").is_file():
                    self.state = "installing_deps"
                    go_binary = install_go_dependencies_and_build(
                        self.root,
                        self.slot,
                        child_env,
                        custom_file=self.start_file,
                        custom_cmd=self.start_command,
                        log_fn=self.append_log,
                    )
                else:
                    go_binary = self.root / ".mall_go_app"

            child_env = self.build_isolated_env()
            self.bp_manifest = self.bp_engine.load_manifest(child_env)

            command = build_command(
                self.root,
                python,
                self.slot,
                custom_cmd=self.start_command,
                custom_file=self.start_file,
                primary_runtime=runtimes["primary"],
                go_binary=go_binary,
                child_env=child_env,
            )
            self.append_log(f"Starting mall{self.slot} (PORT={self.child_web_port}): {' '.join(command)}")
            proc = subprocess.Popen(
                command,
                cwd=self.root,
                env=child_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            with self.lock:
                self.child = proc
                self.child_started_at = time.time()
                self.state = "running"

            def _stream_child_output() -> None:
                assert proc.stdout is not None
                for line in proc.stdout:
                    self.append_log(line.rstrip("\r\n"))
                rc = proc.wait()
                self.append_log(f"Process exited with code {rc}")
                should_autorestart = False
                delay_sec = 5
                attempt_num = 0
                with self.lock:
                    if self.child is proc:
                        ran_for = time.time() - (self.child_started_at or time.time())
                        self.state = "stopped" if rc == 0 else "error"
                        if not STOP_REQUESTED and not self.manual_stop and rc != 0:
                            if ran_for >= 60.0:
                                self._crash_count = 0
                            self._crash_count += 1
                            if self._crash_count <= 5:
                                should_autorestart = True
                                attempt_num = self._crash_count
                                delay_sec = min(60, 5 * (2 ** (self._crash_count - 1)))
                if should_autorestart:
                    self.append_log(
                        f"Unexpected exit (code {rc}). Auto-restarting in {delay_sec}s (attempt {attempt_num}/5)..."
                    )
                    time.sleep(delay_sec)
                    if not STOP_REQUESTED and not self.manual_stop and self.child is proc:
                        self.setup_and_launch(full_rebuild=False)

            threading.Thread(target=_stream_child_output, daemon=True).start()
            return True
        except Exception as exc:
            self.state = "error"
            self.append_log(f"Startup error in mall{self.slot}: {type(exc).__name__}: {exc}")
            return False

    def _execute_local_http_proxy(self, req_item: dict[str, Any]) -> dict[str, Any]:
        req_id = req_item.get("id", "")
        method = req_item.get("method", "GET")
        path = req_item.get("path", "/")
        headers = dict(req_item.get("headers") or {})
        body = base64.b64decode(req_item.get("body_b64", "")) if req_item.get("body_b64") else b""

        target_port = self.child_web_port if _is_port_open(self.child_web_port) else self.fallback_web_port
        try:
            conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=12)
            headers["Host"] = f"127.0.0.1:{target_port}"
            if body:
                headers["Content-Length"] = str(len(body))
            conn.request(method, path, body=body if body else None, headers=headers)
            resp = conn.getresponse()
            resp_body = resp.read()
            resp_headers = {k: v for k, v in resp.getheaders()}
            conn.close()
            return {
                "id": req_id,
                "status": resp.status,
                "headers": resp_headers,
                "body_b64": base64.b64encode(resp_body).decode("ascii"),
            }
        except Exception as exc:
            err_bytes = f"mall{self.slot} proxy error: {exc}".encode("utf-8")
            return {
                "id": req_id,
                "status": 502,
                "headers": {"Content-Type": "text/plain; charset=utf-8"},
                "body_b64": base64.b64encode(err_bytes).decode("ascii"),
            }

    def _handle_remote_action(self, item: dict[str, Any]) -> None:
        action = item.get("action")
        payload = item.get("payload") or {}
        self.append_log(f"Received remote action from MALL controller: {action}")

        if action == "update_config":
            cfg = payload.get("config") or {}
            if "repo" in cfg:
                self.repo_url = str(cfg["repo"]).strip()
            if "github_token" in cfg:
                tok = str(cfg["github_token"]).strip()
                self.token = tok or os.getenv("GITHUB_TOKEN", "").strip() or None
                self.bp_engine.github_token = self.token
            if cfg.get("fallback_archive_url") or cfg.get("fallbackArchiveUrl"):
                self.fallback_archive_url = str(
                    cfg.get("fallback_archive_url") or cfg.get("fallbackArchiveUrl") or ""
                ).strip()
            if "start_command" in cfg:
                self.start_command = str(cfg["start_command"]).strip()
            if "start_file" in cfg:
                self.start_file = str(cfg["start_file"]).strip()
            if "requirements_file" in cfg:
                self.requirements_file = str(cfg["requirements_file"]).strip()
            if "web_port" in cfg:
                self.child_web_port = int(cfg["web_port"])
            if "buildpacks" in cfg and isinstance(cfg["buildpacks"], list):
                self.buildpacks = [str(x) for x in cfg["buildpacks"]]
            if "apt_packages" in cfg and isinstance(cfg["apt_packages"], list):
                self.apt_packages = [str(x) for x in cfg["apt_packages"]]
            if "custom_env" in cfg and isinstance(cfg["custom_env"], dict):
                self.custom_env = {str(k): str(v) for k, v in cfg["custom_env"].items()}
            if "auto_deploy" in cfg:
                self.auto_deploy = bool(cfg["auto_deploy"])
            if self.state == "unconfigured" and self.repo_url and not self.manual_stop:
                threading.Thread(target=self.setup_and_launch, kwargs={"full_rebuild": True}, daemon=True).start()

        elif action == "install_buildpacks":
            if "buildpacks" in payload and isinstance(payload["buildpacks"], list):
                self.buildpacks = [str(x) for x in payload["buildpacks"]]
            if "apt_packages" in payload and isinstance(payload["apt_packages"], list):
                self.apt_packages = [str(x) for x in payload["apt_packages"]]
            c_env = self.build_isolated_env()
            self.state = "installing_buildpacks"
            self.bp_engine.install_all(list(self.buildpacks), list(self.apt_packages), c_env)
            self.bp_manifest = self.bp_engine.load_manifest(c_env)
            if self.child and self.child.poll() is None:
                self.setup_and_launch(full_rebuild=False)
            else:
                self.state = "stopped"

        elif action == "restart":
            self.setup_and_launch(full_rebuild=False)

        elif action in ("rebuild", "start"):
            self.setup_and_launch(full_rebuild=(action == "rebuild"))

        elif action == "stop_child":
            self.manual_stop = True
            self._crash_count = 0
            self.stop_child_process()
            self.state = "stopped"

        elif action == "exec_cmd":
            cmd_str = str(payload.get("command", "")).strip()
            if cmd_str:
                self.append_log(f"$ {cmd_str}")
                c_env = self.build_isolated_env()
                try:
                    proc = subprocess.run(
                        cmd_str,
                        shell=True,
                        cwd=self.root if self.root.exists() else self.base,
                        env=c_env,
                        capture_output=True,
                        text=True,
                        timeout=120,
                        check=False,
                    )
                    combined = (proc.stdout or "") + (proc.stderr or "")
                    for line in combined.splitlines()[-40:]:
                        self.append_log(line)
                    self.cmd_results.append(
                        {"command": cmd_str, "returncode": proc.returncode, "output": combined[-2000:]}
                    )
                except Exception as exc:
                    self.append_log(f"Command execution error: {exc}")

    def _tunnel_step(self) -> bool:
        if not self.master_url:
            self.master_url = _detect_master_url()
            if not self.master_url:
                return False
        url = f"{self.master_url}/api/internal/tunnel/{self.slot}"
        with self.lock:
            pid = self.child.pid if (self.child and self.child.poll() is None) else None
            uptime = int(time.time() - self.child_started_at) if (pid and self.child_started_at) else 0
            out_resps = list(self.http_responses)
            self.http_responses.clear()
            out_cmds = list(self.cmd_results)
            self.cmd_results.clear()
            res_stats = get_node_resource_usage(pid, ram_limit_mb=512.0)
            payload = {
                "slot": self.slot,
                "state": self.state,
                "pid": pid,
                "uptime_sec": uptime,
                "ram_used_mb": res_stats["ram_used_mb"],
                "ram_limit_mb": res_stats["ram_limit_mb"],
                "ram_percent": res_stats["ram_percent"],
                "cpu_percent": res_stats["cpu_percent"],
                "repo_url": self.repo_url,
                "commit_sha": self.current_commit_sha,
                "start_command": self.start_command,
                "child_web_port": self.child_web_port,
                "fallback_web_port": self.fallback_web_port,
                "child_web_listening": _is_port_open(self.child_web_port),
                "fallback_web_listening": True,
                "buildpacks": self.buildpacks,
                "apt_packages": self.apt_packages,
                "bp_manifest": self.bp_manifest,
                "logs": sanitize_logs(self.logs[-200:]),
                "cmd_results": out_cmds,
                "http_responses": out_resps,
            }

        try:
            raw = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=raw,
                headers={"Content-Type": "application/json", "User-Agent": f"MALL-Dyno-{self.slot}/2.2"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                reply = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return False

        pending_http = reply.get("pending_http") or []
        if pending_http:
            for h_req in pending_http:
                h_resp = self._execute_local_http_proxy(h_req)
                with self.lock:
                    self.http_responses.append(h_resp)

        pending_actions = reply.get("pending_actions") or []
        for act in pending_actions:
            if act.get("action") == "update_config":
                self._handle_remote_action(act)
            else:
                threading.Thread(target=self._handle_remote_action, args=(act,), daemon=True).start()

        return bool(pending_http)

    def start_tunnel_loop(self) -> None:
        def _loop() -> None:
            while not STOP_REQUESTED:
                has_immediate = self._tunnel_step()
                time.sleep(0.05 if has_immediate else 2.0)

        threading.Thread(target=_loop, daemon=True).start()

    def start_auto_deploy_watcher(self) -> None:
        """Background GitHub commit watcher (ETag-cached, zero rate-limit on 304) for Heroku-style Auto-Deploy."""
        poll_interval = max(30, int(os.getenv("AUTO_DEPLOY_POLL_SEC", "60") or "60"))

        def _watch() -> None:
            time.sleep(25)
            while not STOP_REQUESTED:
                try:
                    if (
                        self.auto_deploy
                        and self.repo_url
                        and not self.manual_stop
                        and self.state in ("running", "error")
                    ):
                        sha, msg, not_modified = self._fetch_remote_head_commit()
                        if sha and not not_modified:
                            if not self.current_commit_sha:
                                self.current_commit_sha = sha
                            elif sha != self.current_commit_sha:
                                old_short = self.current_commit_sha[:7]
                                new_short = sha[:7]
                                self.append_log(
                                    f"[Auto-Deploy] New GitHub commit detected ({old_short} -> {new_short}): {msg or 'update'}. Starting automatic rebuild..."
                                )
                                self.current_commit_sha = sha
                                self.fetch_config_from_master(force_refresh=True)
                                self.setup_and_launch(full_rebuild=True)
                except Exception:
                    pass
                for _ in range(poll_interval):
                    if STOP_REQUESTED:
                        break
                    time.sleep(1)

        threading.Thread(target=_watch, daemon=True).start()


def main() -> int:
    if len(sys.argv) == 2 and sys.argv[1].strip().lower() in ("api", "mall", "web", "0", "master", "controller"):
        from mall_web import run_mall_server

        return run_mall_server()

    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        print(f"Usage: python launcher.py <api | 1-{MAX_SLOTS}>", file=sys.stderr)
        return 2
    slot = int(sys.argv[1])
    if slot < 1 or slot > MAX_SLOTS:
        print(f"Slot must be 'api' or between 1 and {MAX_SLOTS}.", file=sys.stderr)
        return 2

    supervisor = DynoSlotSupervisor(slot)
    if not supervisor.repo_url and not supervisor.master_url:
        log(f"REPO_{slot} is missing. Add it in Heroku Config Vars or configure via the mall Web Dashboard.")
        return 2

    signal.signal(signal.SIGTERM, stop_child)
    signal.signal(signal.SIGINT, stop_child)

    supervisor.start_fallback_web_server()
    supervisor.start_tunnel_loop()
    supervisor.start_auto_deploy_watcher()

    ok = supervisor.setup_and_launch(full_rebuild=True)
    if not ok and not supervisor.master_url:
        time.sleep(15)
        return 1

    while not STOP_REQUESTED:
        if supervisor.child is not None:
            code = supervisor.child.poll()
            if code is not None and not supervisor.master_url:
                log(f"Project {slot} exited with code {code}")
                return code
        time.sleep(1)

    supervisor.stop_child_process()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
