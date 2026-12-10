#!/usr/bin/env bash
# 演示护槽（guard）、wait_ms 等槽、采集 SIGKILL 强退与 /v1/recover 免重置恢复。
# 用法：
#   docker compose up -d --build   # 或本地 make && python3 service/app.py
#   ./scripts/demo_guard.sh
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080}"
J() { python3 -c 'import sys,json; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }
slots_pid() {
  curl -s "$BASE/v1/slots" | python3 -c 'import sys,json; print(json.load(sys.stdin)["acquire_pid"])'
}

F11='{"film_no":11,"upper":[100,101,102,103,104,105,106,107],"lower":[200,201,202,203,204,205,206,207]}'
F12='{"film_no":12,"upper":[110,111,112,113,114,115,116,117],"lower":[210,211,212,213,214,215,216,217]}'
F13G='{"film_no":13,"upper":[300,301,302,303,304,305,306,307],"lower":[400,401,402,403,404,405,406,407],"guard":true}'
F14='{"film_no":14,"upper":[500,501,502,503,504,505,506,507],"lower":[600,601,602,603,604,605,606,607]}'

echo '================ 一、guard 护槽 + wait_ms 等待写完'
curl -s -XPOST "$BASE/v1/reset" > /dev/null
curl -s -XPOST "$BASE/v1/films" -d "$F11" > /dev/null
curl -s -XPOST "$BASE/v1/films" -d "$F12" > /dev/null
echo '-- 片 13 以 guard 送采：只写上行，槽 0 被护起:'
curl -s -XPOST "$BASE/v1/films" -d "$F13G" | J
echo '-- 不带 wait_ms 读同槽 -> 409:'
curl -s -o /tmp/gsb_demo_409.json -w 'HTTP %{http_code}\n' -XPOST "$BASE/v1/inspections" -d '{"film_no":13}'
J < /tmp/gsb_demo_409.json
echo '-- 另一槽（片 12）照常可验:'
curl -s -XPOST "$BASE/v1/inspections" -d '{"film_no":12}' | J
echo '-- 后台带 wait_ms=8000 等槽，随后补写下行:'
WAIT_OUT="$(mktemp)"
( curl -s -XPOST "$BASE/v1/inspections" -d '{"film_no":13,"wait_ms":8000}' > "$WAIT_OUT" ) &
WAITER=$!
sleep 0.5
curl -s -XPOST "$BASE/v1/acquisition/continue" > /dev/null
wait "$WAITER"
echo '-- 等待者在整帧写完后拿到实读结果:'
J < "$WAIT_OUT"
rm -f "$WAIT_OUT"

echo
echo '================ 二、护槽行间 SIGKILL 采集 -> 在途等槽立即 409'
curl -s -XPOST "$BASE/v1/reset" > /dev/null
curl -s -XPOST "$BASE/v1/films" -d "$F11" > /dev/null
curl -s -XPOST "$BASE/v1/films" -d "$F12" > /dev/null
echo '-- 验片端先读片 11 上行并停在行间（上行将被保留）:'
curl -s -XPOST "$BASE/v1/inspections" -d '{"film_no":11,"hold":true}' | J
echo '-- 片 13 guard 进槽 0，停在上下行之间:'
curl -s -XPOST "$BASE/v1/films" -d "$F13G" > /dev/null
KILL_OUT="$(mktemp)"
( curl -s -XPOST "$BASE/v1/inspections/11/continue" -d '{"wait_ms":15000}' > "$KILL_OUT" ) &
WAITER=$!
sleep 0.6
ACQ_PID="$(slots_pid)"
echo "-- 从 /v1/slots 取得采集 PID=$ACQ_PID，发送 SIGKILL"
kill -9 "$ACQ_PID"
wait "$WAITER"
echo '-- 在途续读等待立即收到 409:'
J < "$KILL_OUT"
rm -f "$KILL_OUT"
sleep 0.3
echo '-- /v1/slots：两进程 PID、采集 SIGKILL 状态、护槽/脏槽片号:'
curl -s "$BASE/v1/slots" | J
echo '-- 恢复前读该槽仍 409，而片 11 已读上行仍可查:'
curl -s -o /tmp/gsb_demo_409b.json -w 'continue HTTP %{http_code}\n' \
  -XPOST "$BASE/v1/inspections/11/continue" -d '{}'
curl -s "$BASE/v1/inspections/11" | J

echo
echo '================ 三、POST /v1/recover 免重置接管'
echo '-- 拉起新采集 ELF 接管原共享帧区（验片 PID 不变）:'
curl -s -XPOST "$BASE/v1/recover" | J
echo '-- 作废片 13 送验 -> 404:'
curl -s -o /tmp/gsb_demo_404.json -w 'inspect 13 HTTP %{http_code}\n' \
  -XPOST "$BASE/v1/inspections" -d '{"film_no":13}'
J < /tmp/gsb_demo_404.json
echo '-- 原停在行间的片 11 续读：读回自身两行，免重扫:'
curl -s -XPOST "$BASE/v1/inspections/11/continue" -d '{}' | J
echo '-- 新片 14 仍从恢复的槽 0 续轮转:'
curl -s -XPOST "$BASE/v1/films" -d "$F14" | J
echo '-- 片 14 整帧验读:'
curl -s -XPOST "$BASE/v1/inspections" -d '{"film_no":14}' | J
rm -f /tmp/gsb_demo_409.json /tmp/gsb_demo_409b.json /tmp/gsb_demo_404.json
echo '演示完成。'
