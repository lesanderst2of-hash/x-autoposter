#!/bin/bash
# Explicit one-time restart of confirmed v1.0 budget stops, never unknown API requests.
set -u
TASK_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)" || exit 1
printf '%s\n' '旧版审核前草稿未保存：本入口允许重新做一次已确认的旧测试，可能再次付费。'
printf '%s\n' '保留全部旧费用与每日 $0.10/月 $0.30 上限。新版已保存草稿将只接续缺少步骤。'
printf '%s\n' '不会重发超时或未确认请求，不会连接发布账号。'
exec bash "$TASK_ROOT/preview-news.command" --restart-confirmed-legacy
