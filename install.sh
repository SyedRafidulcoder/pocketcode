#!/usr/bin/env sh
set -eu

REPO_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

# Ensure Python 3 is installed (Termux-aware)
if ! command -v python3 >/dev/null 2>&1; then
  if [ -n "${PREFIX:-}" ] && command -v pkg >/dev/null 2>&1; then
    echo "Installing python via pkg..."
    pkg install -y python
  else
    echo "Error: python3 is required. Install it first and re-run ./install.sh." >&2
    exit 1
  fi
fi

# Pick bin dir: Termux uses $PREFIX/bin, Linux/macOS uses ~/.local/bin
if [ -n "${PREFIX:-}" ] && [ -d "${PREFIX}/bin" ]; then
  BIN_DIR="${PREFIX}/bin"
else
  BIN_DIR="${HOME}/.local/bin"
  mkdir -p "${BIN_DIR}"
fi

# Write lightweight launchers (zero pip build step, instant startup on phones)
for CMD in pocketcode pc; do
  TARGET="${BIN_DIR}/${CMD}"
  cat > "${TARGET}" <<EOF
#!/usr/bin/env sh
PYTHONPATH="${REPO_DIR}\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m pocketcode "\$@"
EOF
  chmod +x "${TARGET}"
done

echo "✓ Installed 'pocketcode' and 'pc' into ${BIN_DIR}"

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    echo "! Add ${BIN_DIR} to your PATH:"
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac

echo
echo "Next steps:"
echo "  1. Run: pc setup      (configure your API key & model)"
echo "  2. Run: pc            (start coding chat in current directory)"
echo
if [ -n "${TERMUX_VERSION:-}" ]; then
  echo "Termux bonus (optional):"
  echo "  pkg install ripgrep termux-api   # faster search + clipboard/notifications"
fi
