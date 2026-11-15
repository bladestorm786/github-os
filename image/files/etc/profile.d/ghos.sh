# GitHub OS: apps installed with ghos live in ~/.local/bin
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) PATH="$HOME/.local/bin:$PATH"; export PATH ;;
esac

# First interactive shell: say hello.
case $- in *i*) ghos_interactive=1 ;; esac
if [ -n "${ghos_interactive:-}" ] && [ ! -e "$HOME/.local/share/ghos/.welcomed" ] && [ -r /usr/share/ghos/welcome.txt ]; then
  cat /usr/share/ghos/welcome.txt
  mkdir -p "$HOME/.local/share/ghos" && : > "$HOME/.local/share/ghos/.welcomed"
fi
unset ghos_interactive
