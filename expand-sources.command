#!/bin/bash
# Offline update and explicit source expansion, then keyless public RSS diagnostics.
set -u
TASK_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
TASK_PYTHON=''
for TASK_CANDIDATE in python3.14 python3.13 python3.12 python3.11 python3 \
  /Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14 \
  /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if command -v "$TASK_CANDIDATE" >/dev/null 2>&1 && \
    env -u PYTHONPATH -u PYTHONHOME "$TASK_CANDIDATE" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    TASK_PYTHON="$TASK_CANDIDATE"
    break
  fi
done
TASK_EXIT=2
if [[ -n "$TASK_PYTHON" ]]; then
  TASK_TARGET="$(env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" -u "$TASK_ROOT/scripts/update_local.py" --resolve-target)"
  TASK_EXIT=$?
  if [[ "$TASK_EXIT" -eq 0 ]]; then
    printf '%s\n' '请先关闭旧控制台。离线检查并更新所选本机项目，保留原密钥、偏好、预算和账本。'
    env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" -u "$TASK_ROOT/scripts/update_local.py" --target "$TASK_TARGET"
    TASK_EXIT=$?
  fi
  if [[ "$TASK_EXIT" -eq 0 ]]; then
    env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" -u "$TASK_TARGET/scripts/expand_sources.py" --project "$TASK_TARGET"
    TASK_EXIT=$?
  fi
  if [[ "$TASK_EXIT" -eq 0 ]]; then
    printf '%s\n' '开始重新检查公开 RSS；不读取密钥、不调用 AI、不连接 Buffer、不发布。'
    env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" -u "$TASK_TARGET/scripts/source_diagnostic.py" --project "$TASK_TARGET"
    TASK_EXIT=$?
  fi
else
  printf '%s\n' '未找到 Python 3.11+，请使用原项目已安装的 Python。没有安装任何软件。'
fi
if [[ -t 0 ]]; then read -r -p '按回车关闭窗口…' TASK_UNUSED || true; fi
exit "$TASK_EXIT"
