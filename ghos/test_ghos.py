"""Tests for ghos. Run with:  python3 -m unittest -v test_ghos.py

Network tests (real downloads from github.com) run only when GHOS_NETWORK_TESTS=1.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import ghos

HERE = Path(__file__).resolve().parent
CATALOG = HERE.parent / "image/files/usr/share/ghos/catalog.json"


def names(*n):
    return [{"name": x} for x in n]


class AssetPicking(unittest.TestCase):
    def pick(self, assets, arch="x86_64", pattern=None):
        a = ghos.pick_asset(names(*assets), arch, pattern)
        return a["name"] if a else None

    def test_ripgrep_prefers_musl_tarball(self):
        assets = ["ripgrep-14.1.1-aarch64-unknown-linux-gnu.tar.gz",
                  "ripgrep-14.1.1-aarch64-unknown-linux-gnu.tar.gz.sha256",
                  "ripgrep-14.1.1-x86_64-apple-darwin.tar.gz",
                  "ripgrep-14.1.1-x86_64-pc-windows-msvc.zip",
                  "ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz",
                  "ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz.sha256",
                  "ripgrep_14.1.1-1_amd64.deb",
                  "ripgrep-14.1.1-i686-unknown-linux-gnu.tar.gz"]
        self.assertEqual(self.pick(assets), "ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz")
        self.assertEqual(self.pick(assets, "aarch64"), "ripgrep-14.1.1-aarch64-unknown-linux-gnu.tar.gz")

    def test_lazygit_style_names(self):
        assets = ["checksums.txt", "lazygit_0.44.1_Darwin_arm64.tar.gz",
                  "lazygit_0.44.1_Linux_32-bit.tar.gz", "lazygit_0.44.1_Linux_arm64.tar.gz",
                  "lazygit_0.44.1_Linux_x86_64.tar.gz", "lazygit_0.44.1_Windows_x86_64.zip"]
        self.assertEqual(self.pick(assets), "lazygit_0.44.1_Linux_x86_64.tar.gz")
        self.assertEqual(self.pick(assets, "aarch64"), "lazygit_0.44.1_Linux_arm64.tar.gz")

    def test_appimage_without_linux_token(self):
        assets = ["Obsidian-1.7.7.AppImage", "Obsidian-1.7.7-arm64.AppImage",
                  "Obsidian-1.7.7.dmg", "Obsidian-1.7.7.exe", "obsidian_1.7.7_amd64.deb",
                  "obsidian-1.7.7.tar.gz", "obsidian-1.7.7.asar.gz"]
        self.assertEqual(self.pick(assets), "Obsidian-1.7.7.AppImage")
        self.assertEqual(self.pick(assets, "aarch64"), "Obsidian-1.7.7-arm64.AppImage")

    def test_x86_dash_64_and_bare_binary(self):
        self.assertEqual(self.pick(["LocalSend-1.16.1-linux-x86-64.AppImage",
                                    "LocalSend-1.16.1-linux-x86-64.tar.gz",
                                    "LocalSend-1.16.1-linux-arm-64.AppImage"]),
                         "LocalSend-1.16.1-linux-x86-64.AppImage")
        self.assertEqual(self.pick(["jq-linux-amd64", "jq-linux-arm64", "jq-macos-amd64",
                                    "jq-windows-amd64.exe", "jq-1.7.1.tar.gz"]),
                         "jq-linux-amd64")

    def test_catalog_pattern_beats_default(self):
        assets = ["nvim-linux-x86_64.appimage", "nvim-linux-x86_64.appimage.zsync",
                  "nvim-linux-x86_64.tar.gz", "nvim-linux-arm64.tar.gz", "nvim-win64.zip"]
        self.assertEqual(self.pick(assets), "nvim-linux-x86_64.appimage")
        self.assertEqual(self.pick(assets, pattern=r"\.tar\.gz$"), "nvim-linux-x86_64.tar.gz")
        self.assertEqual(self.pick(assets, "aarch64", r"\.tar\.gz$"), "nvim-linux-arm64.tar.gz")

    def test_debug_and_nothing_suitable(self):
        self.assertEqual(self.pick(["tool-linux-x86_64-debug.tar.gz", "tool-linux-x86_64.tar.gz"]),
                         "tool-linux-x86_64.tar.gz")
        self.assertIsNone(self.pick(["tool-darwin.tar.gz", "tool.exe", "source.tar.gz"]))
        self.assertIsNone(self.pick(["tool-linux-x86_64.run"]))


class Specs(unittest.TestCase):
    catalog = json.loads(CATALOG.read_text())["apps"]

    def test_forms(self):
        p = lambda s: ghos.parse_spec(s, self.catalog)
        self.assertEqual(p("ripgrep").slug, "BurntSushi/ripgrep")
        self.assertTrue(p("ripgrep").curated)
        self.assertEqual(p("neovim").asset_pattern, r"\.tar\.gz$")
        s = p("https://github.com/sharkdp/bat.git")
        self.assertEqual((s.slug, s.curated), ("sharkdp/bat", True))
        s = p("someone/thing@v1.2")
        self.assertEqual((s.slug, s.tag, s.curated), ("someone/thing", "v1.2", False))
        with self.assertRaises(ghos.GhosError):
            p("not a repo")

    def test_catalog_is_valid(self):
        for name, e in self.catalog.items():
            self.assertRegex(e["repo"], ghos.SLUG_RE, name)
            self.assertEqual(name, name.lower())


class Trust(unittest.TestCase):
    def test_warnings(self):
        repo = {"stargazers_count": 3, "created_at": "2026-11-01T00:00:00Z", "archived": True,
                "license": None}
        _, w = ghos.trust_report(repo, {"published_at": "2020-01-01T00:00:00Z", "tag_name": "v1"})
        text = " ".join(w)
        for frag in ("3 stars", "2 months", "archived", "licence", "2 years"):
            self.assertIn(frag, text)
        repo = {"stargazers_count": 50000, "created_at": "2016-01-01T00:00:00Z",
                "license": {"spdx_id": "MIT"}}
        _, w = ghos.trust_report(repo, {"published_at": ghos.dt.datetime.now(ghos.dt.timezone.utc)
                                        .isoformat(), "tag_name": "v2"})
        self.assertEqual(w, [])


# ---------------------------------------------------------------------------
# End-to-end with a fake GitHub
# ---------------------------------------------------------------------------


class FakeGitHub:
    def __init__(self):
        self.repos, self.releases, self.files = {}, {}, {}

    def add(self, slug, tag, files: dict[str, bytes], stars=500, digest=True, **repo_extra):
        self.repos[slug] = {"full_name": slug, "stargazers_count": stars,
                            "created_at": "2020-01-01T00:00:00Z",
                            "license": {"spdx_id": "MIT"}, **repo_extra}
        assets = []
        for name, data in files.items():
            url = f"https://example.invalid/{slug}/{tag}/{name}"
            self.files[url] = data
            a = {"name": name, "browser_download_url": url, "size": len(data)}
            if digest:
                a["digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
            assets.append(a)
        rel = {"tag_name": tag, "assets": assets,
               "published_at": ghos.dt.datetime.now(ghos.dt.timezone.utc).isoformat()}
        self.releases.setdefault(slug, {})[tag] = rel
        self.releases[slug]["__latest__"] = rel

    def repo(self, slug):
        return self.repos.get(slug)

    def release(self, slug, tag):
        return self.releases.get(slug, {}).get(tag or "__latest__")

    def download(self, url, dest):
        dest.write_bytes(self.files[url])

    def has_attestation(self, slug, sha):
        return False

    def search(self, q):
        return {"items": []}


def make_tarball(files: dict[str, tuple[bytes, int]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, (data, mode) in files.items():
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode = len(data), mode
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def elf_program() -> bytes:
    """A real Linux program to package: the system's printf binary."""
    return Path(shutil.which("printf")).read_bytes()


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        home = self.tmp / "home"
        home.mkdir()
        self.paths = ghos.Paths(home=home, data=home / ".local/share/ghos",
                                bin=home / ".local/bin",
                                applications=home / ".local/share/applications",
                                catalogs=[CATALOG])
        self.gh = FakeGitHub()
        self.prog = elf_program()
        self.gh.add("acme/hello", "v1.0.0", {
            "hello-v1.0.0-x86_64-unknown-linux-musl.tar.gz": make_tarball({
                "hello-v1.0.0/hello": (self.prog, 0o755),
                "hello-v1.0.0/README.md": (b"readme", 0o644),
                "hello-v1.0.0/lib/libjunk.so.1": (self.prog, 0o755),
            }),
            "hello-v1.0.0-aarch64-unknown-linux-musl.tar.gz": make_tarball({"x": (b"x", 0o644)}),
            "hello-v1.0.0-x86_64-pc-windows-msvc.zip": b"nope",
        })
        patcher = mock.patch.object(ghos, "machine_arch", return_value="x86_64")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp)

    def run_ghos(self, *argv):
        with mock.patch.dict(os.environ, {"PATH": f"{self.paths.bin}:{os.environ['PATH']}"}):
            return ghos.main(list(argv), gh=self.gh, paths=self.paths)

    def run_cmd(self, name, *args, cwd=None):
        return subprocess.run([str(self.paths.bin / name), *args], capture_output=True,
                              text=True, cwd=cwd or self.tmp, env={**os.environ,
                              "HOME": str(self.paths.home)}, check=False)

    def state(self):
        return json.loads(self.paths.state_file.read_text())["apps"]

    def test_install_run_update_remove(self):
        # Not in the catalog, but no trust warnings (500 stars, MIT, old repo) → no prompt.
        self.assertEqual(self.run_ghos("install", "acme/hello"), 0)
        rec = self.state()["acme/hello"]
        self.assertEqual(rec["commands"], ["hello"])  # libjunk.so skipped
        self.assertTrue(rec["verified"])
        self.assertFalse(rec["sandbox"])
        r = self.run_cmd("hello", "hi %s", "there")
        self.assertEqual(r.stdout, "hi there")

        # Already installed → no-op
        self.assertEqual(self.run_ghos("install", "acme/hello"), 0)

        # New release → update replaces old version dir
        self.gh.add("acme/hello", "v2.0.0", {"hello-linux-amd64": self.prog})
        self.assertEqual(self.run_ghos("update", "--check"), 0)
        self.assertEqual(self.state()["acme/hello"]["tag"], "v1.0.0")
        old_path = Path(rec["path"])
        self.assertEqual(self.run_ghos("update"), 0)
        rec2 = self.state()["acme/hello"]
        self.assertEqual(rec2["tag"], "v2.0.0")
        self.assertEqual(rec2["kind"], "binary")
        self.assertFalse(old_path.exists())
        self.assertEqual(self.run_cmd("hello", "v2").stdout, "v2")

        self.assertEqual(self.run_ghos("export"), 0)
        self.assertEqual(self.run_ghos("remove", "hello"), 0)
        self.assertEqual(self.state(), {})
        self.assertFalse((self.paths.bin / "hello").exists())

    def test_pinned_versions_are_not_updated(self):
        self.assertEqual(self.run_ghos("install", "acme/hello@v1.0.0"), 0)
        self.gh.add("acme/hello", "v2.0.0", {"hello-linux-amd64": self.prog})
        self.run_ghos("update")
        self.assertEqual(self.state()["acme/hello"]["tag"], "v1.0.0")

    def test_checksum_mismatch_aborts(self):
        self.gh.add("acme/evil", "v1", {"evil-linux-amd64": self.prog})
        self.gh.releases["acme/evil"]["v1"]["assets"][0]["digest"] = "sha256:" + "0" * 64
        self.assertEqual(self.run_ghos("install", "acme/evil"), 1)
        self.assertNotIn("acme/evil", self.state() if self.paths.state_file.exists() else {})
        self.assertFalse((self.paths.bin / "evil").exists())

    def test_checksum_file_fallback(self):
        data = self.prog
        sums = f"{hashlib.sha256(data).hexdigest()}  tool-linux-amd64\n".encode()
        self.gh.add("acme/tool", "v1", {"tool-linux-amd64": data, "checksums.txt": sums},
                    digest=False)
        self.assertEqual(self.run_ghos("install", "acme/tool"), 0)
        self.assertTrue(self.state()["acme/tool"]["verified"])

    def test_untrusted_repo_needs_confirmation(self):
        self.gh.add("rando/new", "v0.1", {"new-linux-amd64": self.prog}, stars=2)
        with mock.patch("sys.stdin.isatty", return_value=False):
            self.assertEqual(self.run_ghos("install", "rando/new"), 1)
        self.assertFalse((self.paths.bin / "new").exists())
        self.assertEqual(self.run_ghos("--yes", "install", "rando/new"), 0)

    def test_wont_clobber_foreign_files(self):
        self.paths.bin.mkdir(parents=True)
        (self.paths.bin / "hello").write_text("#!/bin/sh\necho mine\n")
        self.assertEqual(self.run_ghos("install", "acme/hello"), 1)
        self.assertIn("mine", (self.paths.bin / "hello").read_text())
        self.assertFalse((self.paths.apps / "acme--hello").exists())

    def test_zip_path_traversal_blocked(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../../escape", "x")
        self.gh.add("acme/zipbomb", "v1", {"zipbomb-linux-x86_64.zip": buf.getvalue()})
        self.assertEqual(self.run_ghos("install", "acme/zipbomb"), 1)
        self.assertFalse((self.tmp / "escape").exists())

    def test_appimage_gets_sandbox_and_desktop_entry(self):
        def fake_extract(appimage, into):
            root = into / "squashfs-root"
            root.mkdir()
            (root / "AppRun").write_bytes(self.prog)
            (root / "AppRun").chmod(0o755)
            (root / "notes.png").write_bytes(b"png")
            (root / "notes.desktop").write_text(
                "[Desktop Entry]\nName=Notes\nExec=AppRun --no-sandbox %U\nTryExec=AppRun\n"
                "Icon=notes\nType=Application\n")
            return True

        self.gh.add("acme/notes", "v3", {"Notes-3.0.AppImage": b"fake appimage"})
        with mock.patch.object(ghos, "_extract_appimage", fake_extract):
            self.assertEqual(self.run_ghos("install", "acme/notes"), 0)
        rec = self.state()["acme/notes"]
        self.assertEqual((rec["kind"], rec["sandbox"]), ("appimage", True))
        desktop = (self.paths.applications / "ghos-acme--notes.desktop").read_text()
        self.assertIn(f"Exec={self.paths.bin / 'notes'} --no-sandbox %U", desktop)
        self.assertNotIn("TryExec", desktop)
        self.assertRegex(desktop, r"Icon=/.*notes\.png")
        self.assertIn("--new-session", (self.paths.bin / "notes").read_text())
        self.run_ghos("remove", "notes")
        self.assertFalse((self.paths.applications / "ghos-acme--notes.desktop").exists())

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap not installed")
    def test_sandboxed_cli(self):
        probe = subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True,
                               check=False)
        if probe.returncode != 0:
            self.skipTest("bwrap can't create namespaces here")
        self.assertEqual(self.run_ghos("install", "--sandbox", "acme/hello"), 0)
        work = self.tmp / "work"
        work.mkdir()
        r = self.run_cmd("hello", "sandboxed", cwd=work)
        self.assertEqual((r.returncode, r.stdout), (0, "sandboxed"), r.stderr)
        # The wrapper must mount a private directory over the real home.
        wrapper = (self.paths.bin / "hello").read_text()
        self.assertIn("--bind " + str(self.paths.appdata / "acme--hello"), wrapper)

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap not installed")
    def test_sandbox_hides_home_even_when_run_from_home(self):
        if subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True,
                          check=False).returncode != 0:
            self.skipTest("bwrap can't create namespaces here")
        self.gh.add("acme/cat", "v1", {"cat-linux-amd64": Path(shutil.which("cat")).read_bytes()})
        self.assertEqual(self.run_ghos("install", "--sandbox", "acme/cat"), 0)
        home = self.paths.home
        (home / "secret.txt").write_text("top secret")
        (home / "project").mkdir()
        (home / "project" / "file.txt").write_text("visible")
        secret = str(home / "secret.txt")
        # Run from inside a project folder: that folder is visible, home isn't.
        r = self.run_cmd("cat", "file.txt", cwd=home / "project")
        self.assertEqual(r.stdout, "visible", r.stderr)
        self.assertNotEqual(self.run_cmd("cat", secret, cwd=home / "project").returncode, 0)
        # Run from home itself (the case the VM test caught) or from /: still hidden.
        for cwd in (home, Path("/")):
            r = self.run_cmd("cat", secret, cwd=cwd)
            self.assertNotEqual(r.returncode, 0, f"secret readable from {cwd}: {r.stdout}")


@unittest.skipUnless(os.environ.get("GHOS_NETWORK_TESTS") == "1", "set GHOS_NETWORK_TESTS=1")
class RealDownload(unittest.TestCase):
    """Real ripgrep release from github.com, with API metadata stubbed."""

    def test_ripgrep(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        paths = ghos.Paths(tmp, tmp / "data", tmp / "bin", tmp / "apps", [CATALOG])
        real = ghos.GitHub()
        base = "https://github.com/BurntSushi/ripgrep/releases/download/14.1.1/"
        name = "ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz"
        fake = FakeGitHub()
        fake.repos["BurntSushi/ripgrep"] = {"full_name": "BurntSushi/ripgrep",
                                            "stargazers_count": 50000,
                                            "created_at": "2016-03-11T00:00:00Z",
                                            "license": {"spdx_id": "Unlicense"}}
        fake.releases["BurntSushi/ripgrep"] = {"__latest__": {
            "tag_name": "14.1.1", "published_at": "2024-09-09T00:00:00Z",
            "assets": [{"name": name, "browser_download_url": base + name, "size": 1},
                       {"name": name + ".sha256", "browser_download_url": base + name + ".sha256",
                        "size": 100}]}}
        fake.download = real.download
        with mock.patch.object(ghos, "machine_arch", return_value="x86_64"):
            self.assertEqual(ghos.main(["install", "ripgrep"], gh=fake, paths=paths), 0)
        rec = json.loads(paths.state_file.read_text())["apps"]["BurntSushi/ripgrep"]
        self.assertTrue(rec["verified"])
        out = subprocess.run([str(paths.bin / "rg"), "--version"], capture_output=True, text=True,
                             check=True)
        self.assertIn("ripgrep 14.1.1", out.stdout)


if __name__ == "__main__":
    unittest.main()
