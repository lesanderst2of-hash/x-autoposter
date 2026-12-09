#!/bin/bash
# Store the X reading token locally. Never send secrets through argv or install software.
set -u
TASK_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
cd -- "$TASK_ROOT" || exit 1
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
TASK_EXIT=2
if [[ -z "$TASK_PYTHON" ]]; then
  printf '%s\n' '未找到Python 3.11或以上，请使用项目已有Python；没有自动安装软件。'
elif [[ ! -f scripts/connect_x_tracker.py || ! -f xautoposter/x_tracker_connection.py ]]; then
  printf '%s\n' '项目文件不完整，请完整解压。'
else
  env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" "$TASK_ROOT/scripts/connect_x_tracker.py"
  TASK_EXIT=$?
fi
if [[ -t 0 ]]; then
  read -r -p '操作结束，按回车关闭窗口…' TASK_UNUSED || true
fi
exit "$TASK_EXIT"
