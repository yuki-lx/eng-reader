#!/bin/sh
# 精读 Reader —— 运行 / 调试入口
#
#   ./runas.sh            前台跑，带调试日志（Ctrl-C 停）
#   ./runas.sh 18800      指定端口
#   ./runas.sh --quiet    前台跑，不带日志
#
# 调试常用的几个后台跑法：
#   nohup ./runas.sh --quiet > server.log 2>&1 &
#   curl -s localhost:18795/api/state | head
#   curl -s -X POST localhost:18795/api/selection -d '{"kind":"word","text":"ephemeral"}'
set -e
cd "$(dirname "$0")"

PORT=18795
QUIET=0
for a in "$@"; do
  case "$a" in
    --quiet) QUIET=1 ;;
    ''|*[!0-9]*) ;;
    *) PORT="$a" ;;
  esac
done

if [ "$QUIET" = "1" ]; then
  exec python3 -u server.py --port "$PORT"
fi
exec python3 -u server.py --port "$PORT" --debug
