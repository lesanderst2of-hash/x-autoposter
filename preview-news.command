#!/bin/bash
# Authorized local-key test only. No account connection or public posting.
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
    printf '%s\n' '真实新闻小额预览：最多一条、三次 AI 请求。与旧计费测试共用 $0.10/日、$0.30/月上限。'
    env -u PYTHONPATH -u PYTHONHOME PYTHONUTF8=1 "$TASK_PYTHON" -u "$TASK_TARGET/preview-news.py" --paid "$@"
    TASK_EXIT=$?
  fi
else
  printf '%s\n' '未找到 Python 3.11+，请使用原项目已安装的 Python。没有安装软件或连接账号。'
fi
if [[ -t 0 ]]; then read -r -p '按回车关闭窗口…' TASK_UNUSED || true; fi
exit "$TASK_EXIT"
