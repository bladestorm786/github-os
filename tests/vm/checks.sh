#!/bin/bash
# Runs INSIDE the booted GitHub OS VM, as the normal user "tester".
set -u
pass=0; fail=0
check() {  # check "description" command...
  local desc=$1; shift
  local out
  if out=$("$@" 2>&1); then
    echo "PASS  $desc"; pass=$((pass+1))
  else
    echo "FAIL  $desc"; fail=$((fail+1))
  fi
  [ -n "$out" ] && printf '%s\n' "$out" | head -8 | sed 's/^/      /'
}
export PATH="$HOME/.local/bin:$PATH"

echo "=== System ==="
check "OS identifies as GitHub OS"     grep -q '^NAME="GitHub OS"' /etc/os-release
check "booted from the GitHub OS image" sh -c 'echo github-os | sudo -S -p "" bootc status --format=json | python3 -c "import json,sys; s=json.load(sys.stdin); print(s[\"status\"][\"booted\"][\"image\"][\"image\"][\"image\"])"'
check "system finished booting"        sh -c 'systemctl is-system-running --wait; systemctl --failed --no-legend | grep -v sshd-keygen || true'
check "graphical login (GDM) running"  systemctl is-active gdm
check "ghos installed"                 ghos --version
check "bubblewrap + gh installed"      sh -c 'bwrap --version && gh --version | head -1'
check "daily auto-update timer on"     systemctl --user is-enabled ghos-update.timer
check "welcome message on first shell" sh -c 'rm -f ~/.local/share/ghos/.welcomed; bash -lic true 2>/dev/null | grep -q "Welcome to GitHub OS"'

echo; echo "=== Installing real apps from GitHub ==="
check "install ripgrep, fd, neovim (catalog)" ghos install ripgrep fd neovim
check "rg runs"   rg --version
check "fd runs"   fd --version
check "nvim runs" sh -c 'nvim --version | head -1'
check "install any repo: sharkdp/hexyl" ghos -y install sharkdp/hexyl
check "hexyl runs" sh -c 'echo hi | hexyl'
check "install a desktop app: localsend (AppImage)" ghos install localsend
check "launcher entry created" sh -c 'ls ~/.local/share/applications/ghos-*.desktop && grep -E "^(Exec|Icon)=" ~/.local/share/applications/ghos-*.desktop'
check "ghos list" ghos list

echo; echo "=== Sandbox ==="
echo "top secret" > ~/secret.txt
mkdir -p ~/project && echo "visible" > ~/project/file.txt
check "install bat sandboxed" ghos install --sandbox bat
check "sandboxed bat can read the folder it runs in" sh -c 'cd ~/project && bat --plain file.txt'
check "sandboxed bat CANNOT read ~/secret.txt" sh -c '! bat --plain ~/secret.txt'

echo; echo "=== Updates and removal ==="
check "update check" ghos update --check
check "remove fd" sh -c 'ghos remove fd && ! command -v fd'
check "export list" ghos export

echo; echo "RESULT: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
