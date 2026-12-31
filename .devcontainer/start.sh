cd "$(dirname "$0")/.."
git pull -q || true
mkdir -p "$HOME/projects"
pgrep -f pocketcode.remote >/dev/null || setsid nohup python3 -m pocketcode.remote --root "$HOME/projects" >/tmp/pocketcode.log 2>&1 &
sleep 5
gh codespace ports visibility 8765:private -c "$CODESPACE_NAME"
gh codespace ports visibility 8765:public -c "$CODESPACE_NAME"
