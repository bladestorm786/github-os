#!/usr/bin/env python3
"""ghos - the GitHub OS package manager.

Installs, updates and removes apps straight from GitHub releases.

    ghos install owner/repo[@tag]     install the latest (or a pinned) release
    ghos install ripgrep              short names come from the curated catalog
    ghos update [--check]             update every unpinned app
    ghos remove owner/repo            uninstall (keeps app data unless --purge)
    ghos list | info | search | export | import

Design notes
------------
* Pure Python standard library, so it runs on a stock Fedora Atomic image.
* Every download is checked against the SHA-256 digest GitHub publishes for
  the release asset (or the project's own checksum file when GitHub has none).
* Before installing from an unknown repo, ghos shows a trust report (stars,
  age, archived, licence, provenance attestation) and asks for confirmation.
* GUI apps (AppImages) run inside a bubblewrap sandbox by default, with a
  private home directory and access to ~/Downloads only. CLI tools can opt in
  with --sandbox.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

__version__ = "0.1.0"

API = os.environ.get("GHOS_API_URL", "https://api.github.com")
USER_AGENT = f"ghos/{__version__}"
WRAPPER_MARK = "# managed-by: ghos"

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


@dataclass
class Paths:
    home: Path
    data: Path  # ~/.local/share/ghos
    bin: Path  # ~/.local/bin
    applications: Path  # ~/.local/share/applications
    catalogs: list[Path] = field(default_factory=list)

    @property
    def apps(self) -> Path:
        return self.data / "apps"

    @property
    def appdata(self) -> Path:
        return self.data / "appdata"

    @property
    def state_file(self) -> Path:
        return self.data / "state.json"

    @classmethod
    def from_env(cls) -> Paths:
        home = Path(os.environ.get("HOME", str(Path.home())))
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", home / ".local/share"))
        data = Path(os.environ.get("GHOS_HOME", xdg_data / "ghos"))
        bindir = Path(os.environ.get("GHOS_BIN_DIR", home / ".local/bin"))
        catalogs = [
            Path(os.environ.get("GHOS_SYSTEM_CATALOG", "/usr/share/ghos/catalog.json")),
            Path("/etc/ghos/catalog.json"),
            data / "catalog.json",
        ]
        return cls(home, data, bindir, xdg_data / "applications", catalogs)


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def info(msg: str) -> None:
    print(_c("1;34", "::") + " " + msg)


def ok(msg: str) -> None:
    print(_c("1;32", "✓") + " " + msg)


def warn(msg: str) -> None:
    print(_c("1;33", "!") + " " + msg, file=sys.stderr)


class GhosError(Exception):
    """An error with a message meant for the user."""


# ---------------------------------------------------------------------------
# GitHub access
# ---------------------------------------------------------------------------


def _token() -> str | None:
    for var in ("GHOS_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(var):
            return os.environ[var]
    if shutil.which("gh"):
        try:
            out = subprocess.run(
                ["gh", "auth", "token"], capture_output=True, text=True, timeout=5, check=False
            )
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return None


class GitHub:
    """Tiny GitHub REST client. Swapped for a fake in tests."""

    def __init__(self) -> None:
        self._token = _token()

    def _request(self, url: str, accept: str = "application/vnd.github+json"):
        headers = {"User-Agent": USER_AGENT, "Accept": accept}
        if self._token and urllib.parse.urlparse(url).hostname == urllib.parse.urlparse(API).hostname:
            headers["Authorization"] = f"Bearer {self._token}"
        return urllib.request.Request(url, headers=headers)

    def get(self, path: str, params: dict | None = None):
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(self._request(url), timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (403, 429) and e.headers.get("X-RateLimit-Remaining") == "0":
                reset = int(e.headers.get("X-RateLimit-Reset", "0"))
                mins = max(1, int((reset - time.time()) / 60))
                raise GhosError(
                    f"GitHub API rate limit reached; try again in ~{mins} min, "
                    "or run `gh auth login` (or set GITHUB_TOKEN) for higher limits."
                ) from e
            body = e.read().decode(errors="replace")[:300]
            raise GhosError(f"GitHub API error {e.code} for {path}: {body}") from e
        except urllib.error.URLError as e:
            raise GhosError(f"Can't reach GitHub: {e.reason}") from e

    def download(self, url: str, dest: Path) -> None:
        req = self._request(url, accept="application/octet-stream")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                while chunk := resp.read(1 << 16):
                    f.write(chunk)
                    done += len(chunk)
                    if total and sys.stderr.isatty():
                        pct = done * 100 // total
                        print(f"\r   downloading… {pct:3d}% of {total / 1e6:.1f} MB",
                              end="", file=sys.stderr)
                if total and sys.stderr.isatty():
                    print(file=sys.stderr)
        except urllib.error.URLError as e:
            raise GhosError(f"Download failed: {url}: {e}") from e

    # Convenience wrappers -------------------------------------------------
    def repo(self, slug: str):
        return self.get(f"/repos/{slug}")

    def release(self, slug: str, tag: str | None):
        if tag:
            return self.get(f"/repos/{slug}/releases/tags/{urllib.parse.quote(tag, safe='')}")
        return self.get(f"/repos/{slug}/releases/latest")

    def has_attestation(self, slug: str, sha256: str) -> bool:
        try:
            res = self.get(f"/repos/{slug}/attestations/sha256:{sha256}")
        except GhosError:
            return False
        return bool(res and res.get("attestations"))

    def search(self, query: str):
        return self.get("/search/repositories",
                        {"q": f"{query} in:name,description", "sort": "stars", "per_page": 10})


# ---------------------------------------------------------------------------
# Specs and catalog
# ---------------------------------------------------------------------------

SLUG_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")


@dataclass
class Spec:
    slug: str
    tag: str | None = None
    curated: bool = False
    asset_pattern: str | None = None  # catalog hint: regex for the right download
    sandbox: bool | None = None  # catalog hint: override the default


def spec_for_repo(slug: str, catalog: dict[str, dict], tag: str | None = None) -> Spec:
    for e in catalog.values():
        if e["repo"].lower() == slug.lower():
            return Spec(slug, tag, True, e.get("asset"), e.get("sandbox"))
    return Spec(slug, tag)


def load_catalog(paths: Paths) -> dict[str, dict]:
    """Merge catalogs: system (/usr/share) < admin (/etc) < user."""
    merged: dict[str, dict] = {}
    for p in paths.catalogs:
        try:
            data = json.loads(p.read_text())
        except FileNotFoundError:
            continue
        except (OSError, json.JSONDecodeError) as e:
            warn(f"ignoring unreadable catalog {p}: {e}")
            continue
        for name, entry in data.get("apps", {}).items():
            merged[name.lower()] = entry
    return merged


def parse_spec(text: str, catalog: dict[str, dict]) -> Spec:
    text = text.strip()
    tag = None
    m = re.match(r"^(?:https?://)?github\.com/([^/]+/[^/#?]+)", text)
    if m:
        text = m.group(1).removesuffix(".git")
    if "@" in text:
        text, tag = text.split("@", 1)
        tag = tag or None
    entry = catalog.get(text.lower())
    if entry:
        return spec_for_repo(entry["repo"], catalog, tag)
    if not SLUG_RE.match(text):
        raise GhosError(f"'{text}' isn't in the catalog and isn't an owner/repo name. "
                        f"Try `ghos search {text}`.")
    return spec_for_repo(text, catalog, tag)


# ---------------------------------------------------------------------------
# Choosing the right release asset
# ---------------------------------------------------------------------------

ARCH_ALIASES = {
    "x86_64": ["x86_64", "x86-64", "amd64", "x64", "linux64"],
    "aarch64": ["aarch64", "arm64", "armv8"],
}
OTHER_ARCHES = ["i386", "i686", "386", "x86", "armv7", "armv7l", "armhf", "armv6", "arm",
                "s390x", "ppc64le", "ppc64", "riscv64", "mips", "mipsel", "loongarch64"]
OTHER_OSES = ["windows", "win", "win32", "win64", "darwin", "macos", "osx", "mac", "apple",
              "freebsd", "openbsd", "netbsd", "android", "ios", "illumos", "solaris"]
SKIP_EXT = (".sha256", ".sha512", ".sha256sum", ".sha512sum", ".md5", ".sig", ".asc", ".pem",
            ".crt", ".sbom", ".spdx", ".json", ".txt", ".yml", ".yaml", ".deb", ".rpm",
            ".apk", ".dmg", ".exe", ".msi", ".pkg", ".msix", ".snap", ".flatpak",
            ".flatpakref", ".zsync", ".intoto.jsonl", ".bundle", ".nupkg", ".vsix", ".whl",
            ".tar.zst", ".zst", ".7z", ".rar", ".jar", ".blockmap")
ARCHIVE_EXT = {".tar.gz": 40, ".tgz": 40, ".tar.xz": 40, ".txz": 40, ".tar.bz2": 38,
               ".tbz": 38, ".tar": 35, ".zip": 30}


def machine_arch() -> str:
    m = os.uname().machine.lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(m, m)


def _has_token(name: str, token: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", name) is not None


def score_asset(name: str, arch: str) -> int | None:
    """Return a score for how well an asset fits this machine, or None to reject."""
    n = name.lower()
    if n.endswith(SKIP_EXT) or "checksum" in n or "sha256sums" in n or n.startswith("source"):
        return None
    if any(_has_token(n, o) for o in OTHER_OSES):
        return None
    mine = ARCH_ALIASES.get(arch, [arch])
    arch_hit = any(_has_token(n, a) for a in mine)
    foreign = [a for a in OTHER_ARCHES + [x for k, v in ARCH_ALIASES.items() if k != arch for x in v]
               if a not in mine]
    if not arch_hit and any(_has_token(n, a) for a in foreign):
        return None

    is_appimage = n.endswith(".appimage")
    linux_hit = _has_token(n, "linux") or _has_token(n, "gnu") or _has_token(n, "musl")
    if not (linux_hit or is_appimage):
        return None

    score = 0
    if arch_hit:
        score += 100
    if is_appimage:
        score += 50
    else:
        ext_score = next((v for ext, v in ARCHIVE_EXT.items() if n.endswith(ext)), None)
        if ext_score is None:
            if re.search(r"\.[a-z][a-z0-9]{0,7}$", n):
                return None  # some other file type (.run, .gz of a man page, …)
            ext_score = 20  # bare binary
        score += ext_score
    if _has_token(n, "musl"):
        score += 5  # statically linked: runs anywhere
    if "debug" in n or "dbg" in n or "symbols" in n:
        score -= 60
    return score


def pick_asset(assets: list[dict], arch: str | None = None,
               pattern: str | None = None) -> dict | None:
    arch = arch or machine_arch()
    if pattern:
        rx = re.compile(pattern.replace("{arch}", arch), re.IGNORECASE)
        assets = [a for a in assets if rx.search(a["name"])]
    best, best_score = None, -1
    for a in assets:
        s = score_asset(a["name"], arch)
        if s is not None and s > best_score:
            best, best_score = a, s
    return best


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def expected_sha256(gh: GitHub, release: dict, asset: dict, tmp: Path) -> tuple[str | None, str]:
    """Find the published SHA-256 for an asset. Returns (digest, source)."""
    digest = asset.get("digest") or ""
    if digest.startswith("sha256:"):
        return digest.split(":", 1)[1].lower(), "GitHub asset digest"

    name = asset["name"]
    candidates = []
    for a in release.get("assets", []):
        n = a["name"].lower()
        if n in (f"{name.lower()}.sha256", f"{name.lower()}.sha256sum"):
            candidates.insert(0, a)
        elif "sha256" in n or "checksum" in n:
            candidates.append(a)
    for c in candidates[:3]:
        if c.get("size", 0) > 1_000_000:
            continue
        path = tmp / ("sum-" + c["name"])
        try:
            gh.download(c["browser_download_url"], path)
        except GhosError:
            continue
        text = path.read_text(errors="replace")
        for line in text.splitlines():
            parts = line.replace("*", " ").split()
            hexes = [p for p in parts if re.fullmatch(r"[0-9a-fA-F]{64}", p)]
            if not hexes:
                continue
            if len(parts) == 1 or any(Path(p).name == name for p in parts):
                return hexes[0].lower(), f"checksum file {c['name']}"
    return None, "none published"


# ---------------------------------------------------------------------------
# Trust report
# ---------------------------------------------------------------------------


def _age_days(iso: str | None) -> int | None:
    if not iso:
        return None
    t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (dt.datetime.now(dt.timezone.utc) - t).days


def trust_report(repo: dict, release: dict) -> tuple[list[str], list[str]]:
    """Return (facts, warnings) about a repo/release."""
    facts, warns = [], []
    stars = repo.get("stargazers_count", 0)
    facts.append(f"{stars:,} stars")
    age = _age_days(repo.get("created_at"))
    if age is not None:
        facts.append(f"repo is {age // 365}y {age % 365 // 30}m old" if age >= 365 else f"repo is {age} days old")
    lic = (repo.get("license") or {}).get("spdx_id")
    facts.append(f"licence {lic}" if lic and lic != "NOASSERTION" else "licence not identified")
    rel_age = _age_days(release.get("published_at"))
    if rel_age is not None:
        facts.append(f"release {release.get('tag_name')} published {rel_age} days ago")

    if stars < 25:
        warns.append(f"only {stars} stars: few people use this")
    if age is not None and age < 60:
        warns.append("repository is less than 2 months old")
    if repo.get("archived"):
        warns.append("repository is archived (no longer maintained)")
    if repo.get("fork"):
        warns.append("this is a fork of another project")
    if not lic or lic == "NOASSERTION":
        warns.append("GitHub couldn't identify an open-source licence")
    if rel_age is not None and rel_age > 730:
        warns.append("latest release is over 2 years old")
    if release.get("prerelease"):
        warns.append("this is a pre-release")
    return facts, warns


def confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


# ---------------------------------------------------------------------------
# Unpacking and finding executables
# ---------------------------------------------------------------------------


def _is_elf(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"\x7fELF"
    except OSError:
        return False


def _safe_extract_zip(zf: zipfile.ZipFile, dest: Path) -> None:
    root = dest.resolve()
    for member in zf.infolist():
        target = (dest / member.filename).resolve()
        if not target.is_relative_to(root):
            raise GhosError(f"refusing unsafe path in archive: {member.filename}")
        if member.filename.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(member) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
        mode = (member.external_attr >> 16) & 0o777
        if mode:
            target.chmod(mode)


def unpack(archive: Path, dest: Path) -> None:
    name = archive.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            _safe_extract_zip(zf, dest)
    else:
        with tarfile.open(archive) as tf:
            tf.extractall(dest, filter="data")  # blocks path traversal / device files


def find_executables(root: Path, repo_name: str) -> list[Path]:
    """Find the program(s) inside an unpacked release."""
    found = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(root).parts
        if any(part in ("lib", "lib32", "lib64", "libexec", "share", "include", "man", "doc",
                        "docs", "completions", "complete", "autocomplete")
               for part in rel[:-1]):
            continue
        if ".so" in p.name or p.suffix in (".a", ".o"):
            continue
        if _is_elf(p):
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            found.append(p)
    exact = [p for p in found if p.name.lower() == repo_name.lower()]
    if exact:
        return exact + [p for p in found if p not in exact and "bin" in p.parts]
    return found[:10]


# ---------------------------------------------------------------------------
# Wrappers, sandbox, desktop entries
# ---------------------------------------------------------------------------


def sandbox_args(paths: Paths, app_dir: Path, appdata: Path, gui: bool) -> list[str]:
    """bubblewrap arguments: read-only OS, private home, network allowed."""
    home = str(paths.home)
    args = [
        "bwrap", "--unshare-all", "--share-net", "--die-with-parent",
        "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--ro-bind-try", "/opt", "/opt",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve",
        "--bind", str(appdata), home,
        "--ro-bind", str(app_dir), str(app_dir),
        "--setenv", "HOME", home,
    ]
    if gui:
        args += [
            "--new-session",
            "--dev-bind-try", "/dev/dri", "/dev/dri",
            "--ro-bind-try", "/sys/dev/char", "/sys/dev/char",
            "--ro-bind-try", "/sys/devices", "/sys/devices",
            "--ro-bind-try", "/tmp/.X11-unix", "/tmp/.X11-unix",
            "--bind-try", f"{home}/Downloads", f"{home}/Downloads",
            "--ro-bind-try", f"{home}/.config/fontconfig", f"{home}/.config/fontconfig",
            "--ro-bind-try", f"{home}/.local/share/fonts", f"{home}/.local/share/fonts",
            "--ro-bind-try", f"{home}/.Xauthority", f"{home}/.Xauthority",
        ]
    return args


def write_wrapper(paths: Paths, name: str, target: Path, app_dir: Path, appdata: Path,
                  sandbox: bool, gui: bool) -> Path:
    paths.bin.mkdir(parents=True, exist_ok=True)
    wrapper = paths.bin / name
    if (wrapper.exists() or wrapper.is_symlink()) and WRAPPER_MARK not in _head(wrapper):
        raise GhosError(f"{wrapper} already exists and wasn't installed by ghos; not overwriting")
    lines = ["#!/bin/sh", WRAPPER_MARK]
    if sandbox:
        appdata.mkdir(parents=True, exist_ok=True)
        args = sandbox_args(paths, app_dir, appdata, gui)
        lines += [
            ('command -v bwrap >/dev/null || { echo "ghos: bubblewrap is needed to run this '
             'sandboxed app (or reinstall with --no-sandbox)" >&2; exit 1; }'),
            'R="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"',
        ]
        extra = ""
        if gui:
            # Display/audio sockets live under $XDG_RUNTIME_DIR; mount only those.
            extra = (' --dir "$R"'
                     ' --ro-bind-try "$R/${WAYLAND_DISPLAY:-wayland-0}" "$R/${WAYLAND_DISPLAY:-wayland-0}"'
                     ' --ro-bind-try "$R/pulse" "$R/pulse"'
                     ' --ro-bind-try "$R/pipewire-0" "$R/pipewire-0"'
                     ' --setenv XDG_RUNTIME_DIR "$R"')
        base = f"{shlex.join(args)}{extra}"
        tail = f'{shlex.quote(str(target))} "$@"'
        if gui:
            lines.append(f"exec {base} {tail}")
        else:
            # CLI tools get the folder you run them from, and nothing else of yours.
            # Run from your home folder (or above it) they get nothing, or the
            # sandbox would see all of home.
            lines += [
                'H=$(cd "$HOME" 2>/dev/null && pwd -P) P=$(pwd -P)',
                'case "$HOME/|$H/" in',
                '  "${PWD%/}"/*|*"|${P%/}"/*)',
                f'    exec {base} --chdir "$HOME" {tail} ;;',
                '  *)',
                f'    exec {base} --bind "$PWD" "$PWD" --chdir "$PWD" {tail} ;;',
                "esac",
            ]
    else:
        lines.append(f'exec {shlex.quote(str(target))} "$@"')
    wrapper.write_text("\n".join(lines) + "\n")
    wrapper.chmod(0o755)
    return wrapper


def _head(path: Path) -> str:
    try:
        with open(path, "r", errors="replace") as f:
            return f.read(200)
    except OSError:
        return ""


def install_desktop_entry(paths: Paths, extracted: Path, app_id: str, wrapper: Path) -> list[str]:
    """Copy an AppImage's .desktop file, pointing it at our wrapper."""
    desktops = sorted(extracted.glob("*.desktop"))
    if not desktops:
        return []
    src = desktops[0]
    icon_path = None
    for cand in [extracted / ".DirIcon", *sorted(extracted.glob("*.png")), *sorted(extracted.glob("*.svg"))]:
        if cand.exists():
            icon_path = cand.resolve()
            break
    out_lines = []
    for line in src.read_text(errors="replace").splitlines():
        if line.startswith("Exec="):
            rest = line[5:].split(" ", 1)
            line = f"Exec={wrapper}" + (" " + rest[1] if len(rest) > 1 else "")
        elif line.startswith("TryExec="):
            continue
        elif line.startswith("Icon=") and icon_path:
            line = f"Icon={icon_path}"
        out_lines.append(line)
    paths.applications.mkdir(parents=True, exist_ok=True)
    fname = f"ghos-{app_id}.desktop"
    (paths.applications / fname).write_text("\n".join(out_lines) + "\n")
    return [fname]


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def load_state(paths: Paths) -> dict:
    try:
        return json.loads(paths.state_file.read_text())
    except FileNotFoundError:
        return {"version": 1, "apps": {}}


def save_state(paths: Paths, state: dict) -> None:
    paths.data.mkdir(parents=True, exist_ok=True)
    tmp = paths.state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(paths.state_file)


def app_id(slug: str) -> str:
    return slug.lower().replace("/", "--")


def find_app(state: dict, name: str, catalog: dict) -> str | None:
    """Accept owner/repo, a catalog short name, or a command name."""
    apps = state["apps"]
    if name.lower() in {k.lower() for k in apps}:
        return next(k for k in apps if k.lower() == name.lower())
    entry = catalog.get(name.lower())
    if entry and entry["repo"] in apps:
        return entry["repo"]
    for slug, rec in apps.items():
        if name in rec.get("commands", []) or slug.split("/")[1].lower() == name.lower():
            return slug
    return None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@dataclass
class Ctx:
    paths: Paths
    gh: GitHub
    catalog: dict
    yes: bool = False


def do_install(ctx: Ctx, spec: Spec, sandbox: bool | None = None, quiet_trust: bool = False,
               pinned: bool | None = None, reinstall: bool = True) -> dict | None:
    paths, gh = ctx.paths, ctx.gh
    repo = gh.repo(spec.slug)
    if not repo:
        raise GhosError(f"GitHub repo {spec.slug} not found")
    slug = repo["full_name"]
    release = gh.release(slug, spec.tag)
    if not release:
        raise GhosError(f"{slug} has no {'release ' + spec.tag if spec.tag else 'published releases'}"
                        " – ghos can only install projects that publish release builds")
    current = load_state(paths)["apps"].get(slug)
    if current and current["tag"] == release["tag_name"] and not reinstall:
        ok(f"{slug} {current['tag']} is already installed")
        return None
    asset = pick_asset(release.get("assets", []), pattern=spec.asset_pattern)
    if not asset:
        names = ", ".join(a["name"] for a in release.get("assets", [])[:8]) or "none"
        raise GhosError(f"{slug} {release['tag_name']} has no Linux {machine_arch()} build "
                        f"(assets: {names})")

    facts, warns = trust_report(repo, release)
    if not quiet_trust:
        info(f"{slug} {release['tag_name']}  ({asset['name']})")
        print("   " + " · ".join(facts))
        if spec.curated:
            ok("in the GitHub OS curated catalog")
        for w in warns:
            warn(w)
    if (warns and not spec.curated and not ctx.yes
            and not confirm("This app isn't in the curated catalog. Install anyway?")):
        raise GhosError("cancelled (use --yes to skip this question)")

    aid = app_id(slug)
    app_root = paths.apps / aid
    version_dir = app_root / re.sub(r"[^A-Za-z0-9._-]", "_", release["tag_name"])
    with tempfile.TemporaryDirectory(prefix="ghos-") as td:
        tmp = Path(td)
        dl = tmp / asset["name"]
        gh.download(asset["browser_download_url"], dl)
        want, source = expected_sha256(gh, release, asset, tmp)
        got = sha256_file(dl)
        if want and want != got:
            raise GhosError(f"checksum mismatch for {asset['name']}!\n"
                            f"   expected {want} ({source})\n   got      {got}\n"
                            "   The download may have been tampered with; nothing was installed.")
        if want:
            ok(f"sha256 verified ({source})")
        else:
            warn("project publishes no checksum; integrity could not be verified")
        attested = gh.has_attestation(slug, got)
        if attested:
            ok("build provenance attestation found (verify with: gh attestation verify)")

        staging = tmp / "stage"
        staging.mkdir()
        kind = "binary"
        lname = asset["name"].lower()
        if lname.endswith(".appimage"):
            kind = "appimage"
            target_file = staging / "app.AppImage"
            shutil.move(dl, target_file)
            target_file.chmod(0o755)
            extracted = _extract_appimage(target_file, staging)
            if extracted:
                target_file.unlink()
                entry = staging / "squashfs-root" / "AppRun"
            else:
                entry = target_file
            commands = {slug.split("/")[1].lower(): entry}
        elif any(lname.endswith(ext) for ext in ARCHIVE_EXT):
            kind = "archive"
            unpack(dl, staging)
            exes = find_executables(staging, slug.split("/")[1])
            if not exes:
                raise GhosError(f"no Linux programs found inside {asset['name']}")
            commands = {}
            for e in exes:
                commands.setdefault(e.name, e)
        else:
            target_file = staging / slug.split("/")[1].lower()
            shutil.move(dl, target_file)
            target_file.chmod(0o755)
            if not _is_elf(target_file):
                raise GhosError(f"{asset['name']} isn't a Linux program")
            commands = {target_file.name: target_file}

        for name in commands:  # fail before touching anything on disk
            w = paths.bin / name
            if (w.exists() or w.is_symlink()) and WRAPPER_MARK not in _head(w):
                raise GhosError(f"{w} already exists and wasn't installed by ghos; not overwriting")
        if version_dir.exists():
            shutil.rmtree(version_dir)
        version_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging), version_dir)
        commands = {n: version_dir / p.relative_to(staging) for n, p in commands.items()}

    gui = kind == "appimage"
    if sandbox is None:
        sandbox = spec.sandbox if spec.sandbox is not None else gui
    if sandbox and not shutil.which("bwrap"):
        warn("bubblewrap (bwrap) isn't installed, so the sandbox can't start; "
             "install it or use --no-sandbox")
    appdata = paths.appdata / aid

    state = load_state(paths)
    old = state["apps"].get(slug)
    wrappers = []
    for name, target in commands.items():
        write_wrapper(paths, name, target, version_dir, appdata, sandbox, gui)
        wrappers.append(name)
    if old:
        for stale in set(old.get("commands", [])) - set(wrappers):
            _remove_wrapper(paths, stale)
    desktop = []
    if gui:
        desktop = install_desktop_entry(paths, version_dir / "squashfs-root", aid,
                                        paths.bin / wrappers[0])
        for stale in set((old or {}).get("desktop", [])) - set(desktop):
            (paths.applications / stale).unlink(missing_ok=True)

    record = {
        "repo": slug,
        "tag": release["tag_name"],
        "asset": asset["name"],
        "sha256": got,
        "verified": bool(want),
        "attested": attested,
        "kind": kind,
        "sandbox": sandbox,
        "commands": wrappers,
        "desktop": desktop,
        "pinned": bool(spec.tag) if pinned is None else pinned,
        "path": str(version_dir),
        "installed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    state["apps"][slug] = record
    save_state(paths, state)
    if old and old.get("path") and old["path"] != str(version_dir):
        shutil.rmtree(old["path"], ignore_errors=True)

    ok(f"installed {slug} {release['tag_name']} → {', '.join(wrappers)}"
       + ("  [sandboxed]" if sandbox else ""))
    if str(paths.bin) not in os.environ.get("PATH", "").split(":"):
        warn(f"{paths.bin} isn't on your PATH yet; open a new terminal or add it")
    return record


def _extract_appimage(appimage: Path, into: Path) -> bool:
    """Unpack an AppImage so it runs without FUSE (and inside the sandbox)."""
    try:
        res = subprocess.run([str(appimage), "--appimage-extract"], cwd=into,
                             capture_output=True, timeout=300, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0 and (into / "squashfs-root" / "AppRun").exists()


def _remove_wrapper(paths: Paths, name: str) -> None:
    w = paths.bin / name
    if w.exists() and WRAPPER_MARK in _head(w):
        w.unlink()


def cmd_install(ctx: Ctx, args) -> int:
    rc = 0
    for raw in args.apps:
        try:
            spec = parse_spec(raw, ctx.catalog)
            do_install(ctx, spec, sandbox=args.sandbox, reinstall=args.reinstall)
        except GhosError as e:
            warn(f"{raw}: {e}")
            rc = 1
    return rc


def cmd_remove(ctx: Ctx, args) -> int:
    state = load_state(ctx.paths)
    rc = 0
    for name in args.apps:
        slug = find_app(state, name, ctx.catalog)
        if not slug:
            warn(f"{name} isn't installed")
            rc = 1
            continue
        rec = state["apps"].pop(slug)
        for c in rec.get("commands", []):
            _remove_wrapper(ctx.paths, c)
        for d in rec.get("desktop", []):
            (ctx.paths.applications / d).unlink(missing_ok=True)
        shutil.rmtree(ctx.paths.apps / app_id(slug), ignore_errors=True)
        if args.purge:
            shutil.rmtree(ctx.paths.appdata / app_id(slug), ignore_errors=True)
        save_state(ctx.paths, state)
        ok(f"removed {slug}")
    return rc


def cmd_list(ctx: Ctx, args) -> int:
    apps = load_state(ctx.paths)["apps"]
    if args.json:
        print(json.dumps(apps, indent=2))
        return 0
    if not apps:
        print("No apps installed yet. Try: ghos install ripgrep")
        return 0
    w = max(len(s) for s in apps)
    for slug, rec in sorted(apps.items()):
        flags = []
        if rec.get("pinned"):
            flags.append("pinned")
        if rec.get("sandbox"):
            flags.append("sandboxed")
        if not rec.get("verified"):
            flags.append("unverified")
        print(f"{slug:<{w}}  {rec['tag']:<14} {', '.join(rec['commands'])}"
              + (f"  ({', '.join(flags)})" if flags else ""))
    return 0


def cmd_update(ctx: Ctx, args) -> int:
    state = load_state(ctx.paths)
    targets = args.apps or list(state["apps"])
    rc, updated = 0, 0
    for name in targets:
        slug = find_app(state, name, ctx.catalog)
        if not slug:
            warn(f"{name} isn't installed")
            rc = 1
            continue
        rec = state["apps"][slug]
        if rec.get("pinned") and not args.apps:
            continue
        try:
            latest = ctx.gh.release(slug, None)
        except GhosError as e:
            warn(f"{slug}: {e}")
            rc = 1
            continue
        if not latest or latest["tag_name"] == rec["tag"]:
            continue
        if args.check:
            print(f"{slug}: {rec['tag']} → {latest['tag_name']}")
            updated += 1
            continue
        try:
            spec = spec_for_repo(slug, ctx.catalog)
            spec.curated = True  # the user already accepted this repo
            do_install(ctx, spec, sandbox=rec.get("sandbox"), quiet_trust=True, pinned=False)
            updated += 1
        except GhosError as e:
            warn(f"{slug}: {e}")
            rc = 1
    if updated == 0:
        ok("everything is up to date")
    elif args.check:
        info(f"{updated} update(s) available; run `ghos update`")
    return rc


def cmd_info(ctx: Ctx, args) -> int:
    spec = parse_spec(args.app, ctx.catalog)
    repo = ctx.gh.repo(spec.slug)
    if not repo:
        raise GhosError(f"GitHub repo {spec.slug} not found")
    release = ctx.gh.release(repo["full_name"], spec.tag) or {}
    print(_c("1", repo["full_name"]) + (f" – {repo['description']}" if repo.get("description") else ""))
    facts, warns = trust_report(repo, release)
    print("  " + " · ".join(facts))
    if spec.curated:
        print("  " + _c("32", "in the curated catalog"))
    for w in warns:
        print("  " + _c("33", "! " + w))
    asset = pick_asset(release.get("assets", []), pattern=spec.asset_pattern)
    print(f"  build for this machine: {asset['name'] if asset else 'none found'}")
    rec = load_state(ctx.paths)["apps"].get(repo["full_name"])
    if rec:
        print(f"  installed: {rec['tag']} ({', '.join(rec['commands'])})")
    return 0


def cmd_search(ctx: Ctx, args) -> int:
    q = args.query.lower()
    hits = [(n, e) for n, e in ctx.catalog.items()
            if q in n or q in e.get("description", "").lower() or q in e["repo"].lower()]
    if hits:
        print(_c("1", "Curated catalog:"))
        for n, e in sorted(hits):
            print(f"  {n:<16} {e['repo']:<34} {e.get('description', '')}")
    res = ctx.gh.search(args.query) or {}
    items = res.get("items", [])
    if items:
        print(_c("1", "On GitHub:"))
        for r in items:
            desc = (r.get("description") or "")[:60]
            print(f"  {r['full_name']:<40} ★{r['stargazers_count']:<7,} {desc}")
    if not hits and not items:
        print("Nothing found.")
    return 0


def cmd_export(ctx: Ctx, args) -> int:
    for slug, rec in sorted(load_state(ctx.paths)["apps"].items()):
        print(f"{slug}@{rec['tag']}" if rec.get("pinned") else slug)
    return 0


def cmd_import(ctx: Ctx, args) -> int:
    lines = Path(args.file).read_text().splitlines() if args.file != "-" else sys.stdin.read().splitlines()
    args.apps = [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]
    args.sandbox, args.reinstall = None, False
    return cmd_install(ctx, args)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ghos", description="GitHub OS package manager: "
                                "install apps straight from GitHub releases.")
    p.add_argument("--version", action="version", version=f"ghos {__version__}")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("install", aliases=["i", "add"], help="install apps")
    s.add_argument("apps", nargs="+", help="owner/repo[@tag], a GitHub URL, or a catalog name")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--sandbox", dest="sandbox", action="store_true", default=None,
                   help="run inside a bubblewrap sandbox (default for GUI apps)")
    g.add_argument("--no-sandbox", dest="sandbox", action="store_false",
                   help="run without a sandbox")
    s.add_argument("--reinstall", action="store_true",
                   help="reinstall even if this version is already installed")
    s.set_defaults(func=cmd_install)

    s = sub.add_parser("remove", aliases=["rm", "uninstall"], help="remove apps")
    s.add_argument("apps", nargs="+")
    s.add_argument("--purge", action="store_true", help="also delete the app's private data")
    s.set_defaults(func=cmd_remove)

    s = sub.add_parser("update", aliases=["up", "upgrade"], help="update installed apps")
    s.add_argument("apps", nargs="*", help="only these apps (pinned apps are skipped otherwise)")
    s.add_argument("--check", action="store_true", help="only show what would update")
    s.set_defaults(func=cmd_update)

    s = sub.add_parser("list", aliases=["ls"], help="list installed apps")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("info", help="show details and a trust report for a repo")
    s.add_argument("app")
    s.set_defaults(func=cmd_info)

    s = sub.add_parser("search", help="search the catalog and GitHub")
    s.add_argument("query")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("export", help="print installed apps (for `ghos import`)")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("import", help="install every app listed in a file ('-' for stdin)")
    s.add_argument("file")
    s.set_defaults(func=cmd_import)
    return p


def main(argv: list[str] | None = None, gh: GitHub | None = None,
         paths: Paths | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = paths or Paths.from_env()
    ctx = Ctx(paths=paths, gh=gh or GitHub(), catalog=load_catalog(paths), yes=args.yes)
    try:
        return args.func(ctx, args)
    except GhosError as e:
        warn(str(e))
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
