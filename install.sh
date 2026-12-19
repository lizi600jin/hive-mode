#!/usr/bin/env bash
set -euo pipefail
SRC_DIR="$(cd "$(dirname "$0")" && pwd -P)"
BIN_DIR="${HIVE_BIN_DIR:-$HOME/.local/bin}"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
PYTHON="$(command -v python3 || true)"
if [[ -z "$PYTHON" ]]; then echo "需要安装 Python 3.10 或更高版本" >&2; exit 1; fi
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else "需要 Python 3.10 或更高版本")'

link_skill() {
  local dir="$1" dest="$1/hive-mode"
  mkdir -p "$dir"
  if [[ "$dest" -ef "$SRC_DIR" ]]; then return; fi
  if [[ -L "$dest" ]]; then
    unlink "$dest"
  elif [[ -e "$dest" ]]; then
    echo "保留已有目录或文件，请手动检查：$dest" >&2
    return
  fi
  ln -s "$SRC_DIR" "$dest"
  echo "[链接] $dest -> $SRC_DIR"
}

link_skill "$HOME/Doubao/skills"
link_skill "$HOME/.agents/skills"
if [[ -n "${HIVE_SKILL_DIR:-}" ]]; then link_skill "$HIVE_SKILL_DIR"; fi
roots=("$DATA_HOME/doubao_cli/agent_mode")
if [[ "$(uname -s)" == Darwin ]]; then
  support="$HOME/Library/Application Support"
  roots+=("$support/doubao_cli/agent_mode")
  for d in "$support/Doubao/User Data"/*/.doubao/agent_mode/workspace; do
    if [[ -d "$d" ]]; then link_skill "$d/.user_skills"; fi
  done
fi
for root in "${roots[@]}"; do
  for d in "$root/workspace" "$root"/*/workspace; do
    if [[ -d "$d" ]]; then link_skill "$d/.user_skills"; fi
  done
done

mkdir -p "$BIN_DIR"
tmp="$(mktemp "$BIN_DIR/.hive.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
printf '#!/usr/bin/env bash\nexec %q -X utf8 %q "$@"\n' "$PYTHON" "$SRC_DIR/hive_cli.py" > "$tmp"
chmod +x "$tmp"
mv -f "$tmp" "$BIN_DIR/hive"
echo "已安装 $BIN_DIR/hive。请将 $BIN_DIR 加入 PATH，再重启终端或豆包桌面版。"
