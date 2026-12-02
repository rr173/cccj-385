#!/usr/bin/env bash
# 端到端 HTTP 流程演示：启动服务（如未运行）-> 播种补印场景 ->
# 求解小字盒 -> 逐页实装 -> 旧印张查询 -> 卸版回执 -> 补印批次规划。
set -euo pipefail
cd "$(dirname "$0")/.."
BASE="${BASE:-http://127.0.0.1:${PORT:-8000}}"
PY=python3

curl_json() { # method path [file]
  local method="$1" path="$2" file="${3:-}"
  if [ -n "$file" ]; then
    curl -sS -X "$method" "$BASE$path" -H 'Content-Type: application/json' --data-binary "@$file"
  else
    curl -sS -X "$method" "$BASE$path" -H 'Content-Type: application/json' -d '{}'
  fi
}

echo "== 健康检查 =="
curl -sS "$BASE/health"; echo

if ! curl -sS -m 2 "$BASE/health" >/dev/null 2>&1; then
  echo "服务未运行，后台启动 start.sh ..."
  PORT="${PORT:-8000}" bash start.sh >state/demo-server.log 2>&1 &
  for _ in $(seq 1 30); do curl -sS -m 2 "$BASE/health" >/dev/null 2>&1 && break; sleep 0.5; done
fi

echo "== 重置并播种补印场景（OLD-KEEP 在机 / OLD-RET 已卸归还 T-C,T-D） =="
curl_json POST /admin/reset >/dev/null
curl_json POST /admin/seed examples/reprint_seed.json | "$PY" -m json.tool

echo "== 求解小字盒 =="
curl_json POST /solve examples/small_box.json > state/demo_solve.json
"$PY" - <<'PY'
import json
p=json.load(open('state/demo_solve.json',encoding='utf-8'))
print('solution_id=',p['solution_id'],'objective=',p['objective']['pages'],
      p['objective']['non_preferred_glyphs'],p['objective']['break_signature'],
      p['objective']['id_sequence'][:4],'...')
open('state/demo_sid.txt','w').write(p['solution_id'])
PY
SID="$(cat state/demo_sid.txt)"

echo "== 逐页确认实装 =="
curl -sS -X POST "$BASE/install" -H 'Content-Type: application/json' \
  -d "{\"solution_id\":\"$SID\",\"page\":1,\"idempotency_key\":\"demo-small-p1\"}" \
  | "$PY" -c 'import json,sys; r=json.load(sys.stdin); print("installed", r["pages_confirmed"], [x["impression_id"] for x in r["impressions"]], "seq", [x["seq"] for x in r["receipts"]])'

echo "== 旧印张查询（按实装读取） =="
curl -sS "$BASE/impressions" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("count",d["count"]); [print(" ",i["impression_id"],i["status"],i["blocks"]) for i in d["impressions"]]'

echo "== 补印批次规划（保留 OLD-KEEP 原实装 + 新页使用归还/在盒字块） =="
curl_json POST /reprint-batch examples/reprint_batch_request.json \
  | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("feasible=",d["feasible"]); [print(" order",s["order"],s["request_id"],s["kind"],s.get("blocks")) for s in d["print_order"]]'

echo "== 违规借用保留实装字块的批次（应失败并给原因） =="
curl_json POST /reprint-batch examples/reprint_bad_request.json \
  | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print("feasible=",d["feasible"],"code=",d["errors"][0]["code"])'

echo "DEMO HTTP FLOW DONE. Base=$BASE"
