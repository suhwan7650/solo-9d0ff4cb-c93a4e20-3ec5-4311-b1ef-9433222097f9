#!/usr/bin/env bash
# 演示两种撕裂读结局。用法：
#   docker compose up -d --build   # 或本地 python3 service/app.py
#   ./scripts/demo.sh
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080}"
J() { python3 -c 'import sys,json; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }

# 片 11 与片 13 灰度值完全相同，证明判定只看来源片号
F11='{"film_no":11,"upper":[100,101,102,103,104,105,106,107],"lower":[200,201,202,203,204,205,206,207]}'
F12='{"film_no":12,"upper":[110,111,112,113,114,115,116,117],"lower":[210,211,212,213,214,215,216,217]}'
F13='{"film_no":13,"upper":[100,101,102,103,104,105,106,107],"lower":[200,201,202,203,204,205,206,207]}'
F13H='{"film_no":13,"upper":[100,101,102,103,104,105,106,107],"lower":[200,201,202,203,204,205,206,207],"hold":true}'

echo '================ 场景 A：读下行时 13 只覆写了上行 -> 两行都属 11'
curl -s -XPOST "$BASE/v1/reset" > /dev/null
curl -s -XPOST "$BASE/v1/films" -d "$F11" > /dev/null
curl -s -XPOST "$BASE/v1/films" -d "$F12" > /dev/null
echo '-- 验片端读片 11 上行后停住:'
curl -s -XPOST "$BASE/v1/inspections" -d '{"film_no":11,"hold":true}' | J
echo '-- 采集端继续曝光，片 13 只写上行:'
curl -s -XPOST "$BASE/v1/films" -d "$F13H" | J
echo '-- 槽状态（上行已被 13 覆写，下行仍是 11）:'
curl -s "$BASE/v1/slots" | J
echo '-- 验片端读下行:'
curl -s -XPOST "$BASE/v1/inspections/11/continue" | J
curl -s -XPOST "$BASE/v1/acquisition/continue" > /dev/null

echo
echo '================ 场景 B：等 13 整帧写完才读下行 -> 报 11、13，重扫'
curl -s -XPOST "$BASE/v1/reset" > /dev/null
curl -s -XPOST "$BASE/v1/films" -d "$F11" > /dev/null
curl -s -XPOST "$BASE/v1/films" -d "$F12" > /dev/null
curl -s -XPOST "$BASE/v1/inspections" -d '{"film_no":11,"hold":true}' > /dev/null
echo '-- 片 13 整帧写完（灰度与片 11 完全相同）:'
curl -s -XPOST "$BASE/v1/films" -d "$F13" | J
echo '-- 验片端读下行:'
curl -s -XPOST "$BASE/v1/inspections/11/continue" | J
echo '-- 试扫后按送验片号查询:'
curl -s "$BASE/v1/inspections/11" | J
