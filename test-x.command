#!/bin/bash
# Buffer-only onboarding/test. Credentials never enter argv or shell history.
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
    printf '%s\n' '允许公开发布1条固定测试帖。同频道已有提交时只核对；不调用AI，全天自动发布仍关闭。'
    env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" -u "$TASK_TARGET/scripts/connect_buffer.py" --test --publish-one
    TASK_EXIT=$?
  fi
else
  printf '%s\n' '未找到Python 3.11+。请使用原项目已安装的Python；没有安装软件或连接账号。'
fi
if [[ -t 0 ]]; then read -r -p '操作结束，按回车关闭窗口…' TASK_UNUSED || true; fi
exit "$TASK_EXIT"
