# GitHub OS

**A Linux desktop where your apps come straight from GitHub.**

GitHub OS is Fedora Silverblue (a locked-down, image-based GNOME desktop) plus
**`ghos`**, a package manager that installs, updates and removes apps directly
from GitHub releases. You don't need an app store, and nobody has to repackage the apps.

Example session (repo stats are illustrative):

```console
$ ghos install ripgrep
:: BurntSushi/ripgrep 14.1.1  (ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz)
   50,000 stars · repo is 10y 8m old · licence Unlicense · release 14.1.1 published 797 days ago
✓ in the GitHub OS curated catalog
! latest release is over 2 years old
✓ sha256 verified (checksum file ripgrep-14.1.1-x86_64-unknown-linux-musl.tar.gz.sha256)
✓ installed BurntSushi/ripgrep 14.1.1 → rg

$ ghos install obsidian                # desktop apps run sandboxed
$ ghos install sharkdp/bat             # any repo that publishes Linux builds
$ ghos list
$ ghos update                          # also runs automatically every day
```

## How it works

| Piece | What it does |
|---|---|
| **Picking the right file** | Reads the release's assets and scores them for your machine (Linux, x86_64/aarch64). Prefers AppImages for desktop apps, then tarballs, zips and plain binaries. It skips Windows/macOS builds, checksums and other non-app files. |
| **Integrity** | Every download is checked against the SHA-256 digest GitHub publishes for the asset, or the project's own checksum file. If they don't match, nothing is installed. ghos also reports build-provenance attestations. |
| **Trust report** | Before installing from a repo that isn't in the curated catalog, ghos shows stars, repo age, licence and release age. It warns about new, tiny, archived, forked or abandoned projects and asks you to confirm. |
| **Sandbox** | Desktop apps (AppImages) run inside a [bubblewrap](https://github.com/containers/bubblewrap) sandbox. The system is read-only, the app gets a **private home folder** and can see only `~/Downloads`. CLI tools can opt in with `--sandbox`, which gives them only the folder you run them from. |
| **No FUSE needed** | AppImages are unpacked at install time, so they start fast and work inside the sandbox. They also get a proper launcher entry with an icon. |
| **Curated catalog** | `/usr/share/ghos/catalog.json` gives short names (`ghos install neovim`) and marks trusted apps. Admins can extend it in `/etc/ghos/catalog.json`, users in `~/.local/share/ghos/catalog.json`. |
| **Auto-updates** | A systemd user timer runs `ghos update` daily. Apps pinned with `@tag` are left alone. |
| **The OS itself** | Built as a bootable container image (bootc). The base OS updates atomically and rolls back if something breaks, and it stays separate from your apps. |

## Commands

```text
ghos install <app>...        owner/repo, owner/repo@tag, a GitHub URL, or a catalog name
       --sandbox / --no-sandbox   override the default
       --reinstall                reinstall the same version
ghos remove <app>... [--purge]    --purge also deletes the app's private data
ghos update [app...] [--check]
ghos list [--json]
ghos info <app>              trust report + which download fits this machine
ghos search <words>          catalog first, then GitHub
ghos export > apps.txt       move your apps to another machine…
ghos import apps.txt         …and install them all there
ghos -y …                    don't ask questions
```

Run `gh auth login` once (or set `GITHUB_TOKEN`) to raise GitHub's API limit
from 60 to 5,000 requests an hour.

## Try it

**Just the package manager**, on any Linux with Python 3.12+:

```sh
install -m 755 ghos/ghos.py ~/.local/bin/ghos
mkdir -p ~/.local/share/ghos && cp image/files/usr/share/ghos/catalog.json ~/.local/share/ghos/
ghos install ripgrep
```

**The whole OS.** Pushing to `main` runs `.github/workflows/build.yml`. That
workflow tests ghos, builds the image and publishes it to
`ghcr.io/<you>/github-os` (make the package public in GitHub → Packages). Then:

* **Already on Fedora Silverblue/Kinoite/Bluefin/Bazzite?** Switch over, then reboot:
  `sudo bootc switch ghcr.io/<you>/github-os:latest`
  To go back, run `sudo bootc rollback`.
* **Fresh install.** Run the *Build installer ISO* workflow from the Actions tab,
  download the ISO artifact and write it to a USB stick.
* **Locally.** Run `podman build -f image/Containerfile -t github-os .`

## Layout

```text
ghos/ghos.py                 the package manager (pure Python stdlib, one file)
ghos/test_ghos.py            unit + end-to-end tests  (python3 -m unittest test_ghos.py)
image/Containerfile          the OS image
image/files/                 files copied into the image (catalog, systemd timer, shell setup)
.github/workflows/           CI: test → build → push image; manual ISO build
```

## Roadmap

- [ ] Graphical "GitHub Store" app (GTK) on top of `ghos`
- [ ] Per-app sandbox permissions in the catalog (camera, Documents, no-network…)
- [ ] Verify attestations cryptographically (sigstore), not just detect them
- [ ] Support `.tar.zst` and `.deb`/`.rpm` assets (via containers)
- [ ] Community catalog repo with review via pull requests
- [ ] Atomic app updates with one-step rollback (`ghos rollback <app>`)

## Status

This is a prototype. `ghos` is tested, including a real ripgrep install from
github.com. The OS image recipe follows the standard Fedora bootc pattern but
still needs its first CI build. The desktop-app sandbox hasn't been tried on a
real GNOME session yet. Some Electron apps may need D-Bus access or `--no-sandbox`
until per-app permissions land.
