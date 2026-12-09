#!/bin/bash
# Offline startup only: no automatic downloads, pip installs, keys or account access.
set -u
TASK_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
cd -- "$TASK_ROOT" || exit 1

fail() {
  printf '%s\n' "$1"
  if [[ -t 0 ]]; then
    read -r -p '按回车关闭这个窗口…' TASK_UNUSED || true
  fi
  exit 2
}

[[ -f scripts/start_console.py && -f config/settings.json ]] || \
  fail '项目文件不完整，请先完整解压，保留启动脚本与项目文件的相对位置。'

# Prefer an already-created environment, then a compatible installed Python.
TASK_PYTHON=''
for TASK_CANDIDATE in "$TASK_ROOT/.venv/bin/python" python3.14 python3.13 python3.12 python3.11 python3 \
  /opt/homebrew/bin/python3 /usr/local/bin/python3 \
  /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 \
  /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
  /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
  /Library/Frameworks/Python.framework/Versions/3.11/bin/python3; do
  if command -v "$TASK_CANDIDATE" >/dev/null 2>&1 && \
    env -u PYTHONPATH -u PYTHONHOME "$TASK_CANDIDATE" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    TASK_PYTHON="$TASK_CANDIDATE"
    break
  fi
done
[[ -n "$TASK_PYTHON" ]] || fail '未找到 Python 3.11 或以上。请安装 Python 后重新打开本脚本；没有自动安装任何软件。'
printf '%s\n' '正在进行本地自检，然后打开离线控制台。不会连接账号或产生 API 费用。'
env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" "$TASK_ROOT/scripts/start_console.py"
TASK_EXIT=$?
[[ "$TASK_EXIT" -eq 0 || "$TASK_EXIT" -eq 130 ]] || fail '启动未完成，请查看上方自检提示。也可在项目目录运行 python3 -m xautoposter doctor。'
exit "$TASK_EXIT"
