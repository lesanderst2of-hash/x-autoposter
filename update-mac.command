#!/bin/bash
# Offline, reversible code/config update; never load or copy credentials/ledgers.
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
if [[ -z "$TASK_PYTHON" ]]; then
  printf '%s\n' '未找到 Python 3.11+，请使用原项目已安装的 Python。没有安装任何软件。'
  exit 2
fi
TASK_TARGET="$(env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" -u "$TASK_ROOT/scripts/update_local.py" --resolve-target)"
TASK_EXIT=$?
if [[ "$TASK_EXIT" -eq 0 ]]; then
  printf '%s\n' '将新代码与运营设置应用到所选本机项目。保留密钥和账本；不连接账号、不产生费用。'
  env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" -u "$TASK_ROOT/scripts/update_local.py" --target "$TASK_TARGET"
  TASK_EXIT=$?
fi
if [[ -t 0 ]]; then read -r -p '按回车关闭窗口…' TASK_UNUSED || true; fi
exit "$TASK_EXIT"
