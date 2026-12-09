#!/bin/bash
# Human-operated setup only. No upstream installer or browser access.
set -u
TASK_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
cd -- "$TASK_ROOT" || exit 1
TASK_PYTHON="$TASK_ROOT/.venv-x-reader/bin/python"
if [[ ! -x "$TASK_PYTHON" ]]; then
  TASK_PYTHON="$TASK_ROOT/.venv/bin/python"
fi
if [[ ! -x "$TASK_PYTHON" ]]; then
  TASK_PYTHON=python3
fi
env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" "$TASK_ROOT/scripts/connect_x_reader.py"
TASK_EXIT=$?
if [[ -t 0 ]]; then
  read -r -p '操作结束，按回车关闭窗口…' TASK_UNUSED || true
fi
exit "$TASK_EXIT"
