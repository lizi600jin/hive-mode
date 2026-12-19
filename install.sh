#!/usr/bin/env bash
set -euo pipefail
SRC_DIR="$(cd "$(dirname "$0")" && pwd -P)"
BIN_DIR="${HIVE_BIN_DIR:-$HOME/.local/bin}"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"

find_python() {
  local c
  for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1; then
      if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' >/dev/null 2>&1; then
        command -v "$c"; return 0
      fi
    fi
  done
  # Doubao desktop / standalone CLI bundled Python runtime (sandbox_runtime/bases/<hash>/python/bin/python3).
  local ud bases d
  for ud in \
    "$HOME/Library/Application Support/Doubao/User Data" \
    "$HOME/Library/Application Support/Doubao" \
    "$DATA_HOME/Doubao/User Data" \
    "$HOME/.config/Doubao/User Data" \
    "$DATA_HOME/doubao_cli/sandbox_envs_dir/sandbox_runtime/bases" \
    "$HOME/.doubao_cli/sandbox_envs_dir/sandbox_runtime/bases"; do
    if [[ "$ud" == */sandbox_runtime/bases ]]; then bases="$ud"; else bases="$ud/sandbox_runtime/bases"; fi
    [[ -d "$bases" ]] || continue
    # Newest base first (matches the way the desktop runtime upgrades itself).
    while IFS= read -r d; do
      [[ -n "$d" ]] || continue
      for c in "$d/python/bin/python3" "$d/python/bin/python"; do
        if [[ -x "$c" ]] && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' >/dev/null 2>&1; then
          echo "$c"; return 0
        fi
      done
    done < <(ls -1dt "$bases"/*/ 2>/dev/null || true)
  done
  return 1
}

link_skill() {
  local dir="$1" dest="$1/hive-mode"
  mkdir -p "$dir"
  if [[ -L "$dest" ]]; then
    if [[ "$dest" -ef "$SRC_DIR" ]]; then return; fi
    ln -sfn "$SRC_DIR" "$dest" && { echo "[链接] $dest -> $SRC_DIR"; return; }
  elif [[ -e "$dest" ]]; then
    if [[ "$dest" -ef "$SRC_DIR" ]]; then return; fi
    echo "保留已有目录或文件，请手动检查：$dest" >&2
    return
  fi
  if ln -s "$SRC_DIR" "$dest" 2>/dev/null; then
    echo "[链接] $dest -> $SRC_DIR"
    return
  fi
  # Fallback when symlinks are unavailable (e.g. some filesystems): copy plugin files.
  mkdir -p "$dest"
  cp -f "$SRC_DIR"/*.py "$SRC_DIR"/*.md "$SRC_DIR"/*.html "$dest/" 2>/dev/null || true
  [[ -f "$SRC_DIR/LICENSE" ]] && cp -f "$SRC_DIR/LICENSE" "$dest/" || true
  if [[ -d "$SRC_DIR/assets/avatars" ]]; then mkdir -p "$dest/assets/avatars" && cp -f "$SRC_DIR/assets/avatars"/*.png "$dest/assets/avatars/" 2>/dev/null || true; fi
  echo "[复制] 无法创建符号链接，已复制插件文件到 $dest（更新时请手动同步）" >&2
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
elif [[ "$(uname -s)" == Linux ]]; then
  for d in \
    "$DATA_HOME/Doubao/User Data"/*/.doubao/agent_mode/workspace \
    "$HOME/.config/Doubao/User Data"/*/.doubao/agent_mode/workspace; do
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
cat > "$tmp" <<EOF
#!/usr/bin/env bash
set -euo pipefail
HIVE_CLI_PY="\${HIVE_CLI_PY:-$SRC_DIR/hive_cli.py}"
find_python() {
  local c d ud bases
  for c in python3 python; do
    if command -v "\$c" >/dev/null 2>&1 && "\$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' >/dev/null 2>&1; then
      command -v "\$c"; return 0
    fi
  done
  for ud in \\
    "\$HOME/Library/Application Support/Doubao/User Data" \\
    "\$HOME/Library/Application Support/Doubao" \\
    "\${XDG_DATA_HOME:-\$HOME/.local/share}/Doubao/User Data" \\
    "\$HOME/.config/Doubao/User Data" \\
    "\${XDG_DATA_HOME:-\$HOME/.local/share}/doubao_cli/sandbox_envs_dir/sandbox_runtime/bases" \\
    "\$HOME/.doubao_cli/sandbox_envs_dir/sandbox_runtime/bases"; do
    if [[ "\$ud" == */sandbox_runtime/bases ]]; then bases="\$ud"; else bases="\$ud/sandbox_runtime/bases"; fi
    [[ -d "\$bases" ]] || continue
    while IFS= read -r d; do
      [[ -n "\$d" ]] || continue
      for c in "\$d/python/bin/python3" "\$d/python/bin/python"; do
        if [[ -x "\$c" ]] && "\$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' >/dev/null 2>&1; then
          echo "\$c"; return 0
        fi
      done
    done < <(ls -1dt "\$bases"/*/ 2>/dev/null || true)
  done
  return 1
}
PYTHON="\$(find_python || true)"
if [[ -z "\$PYTHON" ]]; then
  echo "[hive] 未找到 Python 3.10+ 运行时，请重新运行 install.sh 或安装豆包桌面版。" >&2
  exit 1
fi
exec "\$PYTHON" -X utf8 "\$HIVE_CLI_PY" "\$@"
EOF
chmod +x "$tmp"
mv -f "$tmp" "$BIN_DIR/hive"
echo "已安装 $BIN_DIR/hive。请将 $BIN_DIR 加入 PATH，再重启终端或豆包桌面版。"