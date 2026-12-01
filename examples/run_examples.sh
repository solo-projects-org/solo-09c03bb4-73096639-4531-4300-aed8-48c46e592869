#!/usr/bin/env bash
# 可试跑的 API 请求：四家实验室各报一次，随后按实验室查询、列出待复核/待补，
# 再演示一次“换报”（改一家报数）和一次“非法整表”（被拒绝、旧结果不变）。
# 用法：BASE_URL=http://127.0.0.1:8000 ./examples/run_examples.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
DATA_TMP="$(mktemp -d)"
trap 'rm -rf "$DATA_TMP"' EXIT

req() {
  local method="$1" path="$2" body="${3:-}"
  local out="$DATA_TMP/out.json"
  local status
  if [[ -n "$body" ]]; then
    status=$(curl -sS -o "$out" -w '%{http_code}' -X "$method" "$BASE_URL$path" \
      -H 'Content-Type: application/json' --data-binary "$body")
  else
    status=$(curl -sS -o "$out" -w '%{http_code}' -X "$method" "$BASE_URL$path")
  fi
  echo "==> $method $path -> HTTP $status"
  jq . "$out" 2>/dev/null || cat "$out"
  echo
}

echo "### 0. 健康检查与预置试样/容差"
req GET /health
req GET /samples

echo "### 1. 四家实验室整表提交 C-28-001（LAB-A 故意偏离）"
req POST /reports '{"lab_id":"LAB-A","items":[{"sample_id":"C-28-001","strength_28d_mpa":46.5}]}'
req POST /reports '{"lab_id":"LAB-B","items":[{"sample_id":"C-28-001","strength_28d_mpa":42.1},{"sample_id":"C-28-002","strength_28d_mpa":38.9}]}'
req POST /reports '{"lab_id":"LAB-C","items":[{"sample_id":"C-28-001","strength_28d_mpa":41.9},{"sample_id":"C-28-002","strength_28d_mpa":39.1}]}'
req POST /reports '{"lab_id":"LAB-D","items":[{"sample_id":"C-28-001","strength_28d_mpa":42.2},{"sample_id":"C-28-002","strength_28d_mpa":39.0}]}'

echo "### 2. 按实验室查本家报数、参考值、判定"
req GET /labs/LAB-A/results
req GET /labs/LAB-B/results

echo "### 3. 主办方视角：需要复核 / 待补的报告"
req GET /reviews
req GET '/reviews?verdict=review'
req GET '/reviews?sample_id=C-28-002'

echo "### 4. 换报：LAB-A 修正 C-28-001 的报数，相关各家判定一起刷新"
req POST /reports '{"lab_id":"LAB-A","items":[{"sample_id":"C-28-001","strength_28d_mpa":42.0},{"sample_id":"C-28-002","strength_28d_mpa":39.0}]}'
req GET /labs/LAB-A/results
req GET '/reviews?verdict=review'
req GET /labs/LAB-D/results

echo "### 5. 非法整表被拒绝（未知试样），旧结果保持不变"
req POST /reports '{"lab_id":"LAB-A","items":[{"sample_id":"C-28-999","strength_28d_mpa":42.0}]}'
req GET /labs/LAB-A/results
