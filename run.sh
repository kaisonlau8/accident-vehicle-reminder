#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
PYTHON="$ROOT/.venv/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "虚拟环境不存在，先运行: python3 $ROOT/scripts/bootstrap.py" >&2
  exit 1
fi

# shellcheck disable=SC1091
if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck source=/dev/null
  source "$ROOT/.env"
  set +a
fi

MODE="test"
SKIP_CRAWL=""
TEST_PHONE="${ADMIN_MOBILE:-}"
CONSOLE=""
CONSOLE_PORT="9000"
CONSOLE_HOST="127.0.0.1"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --test)      MODE="test"; shift ;;
    --prod)      MODE="prod"; shift ;;
    --skip-crawl) SKIP_CRAWL="--skip-crawl"; shift ;;
    --test-phone) TEST_PHONE="$2"; shift 2 ;;
    --morning)   MODE="morning"; shift ;;
    --evening)   MODE="evening"; shift ;;
    --console)   CONSOLE="yes"; shift ;;
    --port)      CONSOLE_PORT="$2"; shift 2 ;;
    --host)      CONSOLE_HOST="$2"; shift 2 ;;
    -h|--help)
      echo "用法: ./run.sh [选项]"
      echo ""
      echo "  --test          测试模式：所有消息发给测试手机号（默认）"
      echo "  --prod          正式模式：定时调度常驻运行"
      echo "  --morning       仅执行10:00任务（告警+门店/区域报表）"
      echo "  --evening       仅执行17:00报表（门店/区域/全国报表）"
      echo "  --skip-crawl    使用当前本地快照，不重新请求更新"
      echo "  --test-phone N  测试手机号（默认读取 ADMIN_MOBILE 环境变量）"
      echo "  --console       启动 Web 控制台（端口9000）"
      echo "  --port N        Web 控制台端口（默认9000，需配合 --console）"
      echo "  --host ADDR     Web 控制台监听地址（默认127.0.0.1，需配合 --console）"
      exit 0
      ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done

echo "========================================"

if [[ "$CONSOLE" == "yes" ]]; then
  echo "  事故车提醒系统 — Web 控制台"
  echo "  地址: http://${CONSOLE_HOST}:${CONSOLE_PORT}"
  echo "========================================"
  exec "$PYTHON" "$ROOT/scripts/web_console.py" --host "$CONSOLE_HOST" --port "$CONSOLE_PORT"
fi

case "$MODE" in
  test)
    echo "  事故车提醒系统 — 测试模式（接收号码: $TEST_PHONE）"
    echo "========================================"
    exec "$PYTHON" "$ROOT/scripts/scheduler.py" --test --test-phone "$TEST_PHONE" ${SKIP_CRAWL:-}
    ;;
  prod)
    if [[ -z "$SKIP_CRAWL" ]]; then
      echo "  事故车提醒系统 — 正式定时模式（10:00 / 17:00）"
      echo "========================================"
      exec "$PYTHON" "$ROOT/scripts/scheduler.py"
    else
      echo "  事故车提醒系统 — 正式模式（单次执行）"
      echo "========================================"
      exec "$PYTHON" "$ROOT/scripts/scheduler.py" --now ${SKIP_CRAWL:-}
    fi
    ;;
  morning)
    echo "  事故车提醒系统 — 仅10:00任务（正式）"
    echo "========================================"
    exec "$PYTHON" "$ROOT/scripts/scheduler.py" --morning ${SKIP_CRAWL:-}
    ;;
  evening)
    echo "  事故车提醒系统 — 仅17:00报表（正式）"
    echo "========================================"
    exec "$PYTHON" "$ROOT/scripts/scheduler.py" --evening ${SKIP_CRAWL:-}
    ;;
esac
