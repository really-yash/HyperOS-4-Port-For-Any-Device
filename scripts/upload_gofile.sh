#!/usr/bin/env bash
# Benchmark Gofile servers and upload output file at maximum speed
# Usage: upload_gofile.sh <file_path> [gofile_token]

set -euo pipefail

FILE_PATH="${1:?Usage: upload_gofile.sh <file_path> [gofile_token]}"
TOKEN="${2:-}"

if [ ! -f "$FILE_PATH" ]; then
  echo "::error::Upload file not found: $FILE_PATH"
  exit 1
fi

FNAME=$(basename "$FILE_PATH")
FSIZE=$(stat -c%s "$FILE_PATH")
HUMAN_SIZE=$(numfmt --to=iec-i --suffix=B "$FSIZE")

echo ">>> Benchmarking Gofile upload servers..."
SERVERS_JSON=$(curl -fsSL --max-time 15 "https://api.gofile.io/servers" || echo '{}')
CANDIDATES=$(echo "$SERVERS_JSON" | jq -r '.data.servers[] | select(.zone=="na") | .name' 2>/dev/null | head -n 6 || true)

BEST_URL="https://upload.gofile.io/uploadfile"
BEST_NAME="upload.gofile.io"
BEST_MS=999999

for srv in $CANDIDATES; do
  T=$(curl -o /dev/null -sS --max-time 5 -w '%{time_connect}' "https://${srv}.gofile.io/contents/uploadfile" || echo "99")
  MS=$(awk "BEGIN{printf \"%d\", $T * 1000}")
  echo "  ${srv}.gofile.io connect: ${MS}ms"
  if [ "$MS" -lt "$BEST_MS" ] && [ "$MS" -gt 0 ]; then
    BEST_MS=$MS
    BEST_NAME="$srv"
    BEST_URL="https://${srv}.gofile.io/contents/uploadfile"
  fi
done

echo ">>> Selected fastest server: $BEST_NAME (${BEST_MS}ms) -> $BEST_URL"
echo ">>> Uploading $FNAME ($HUMAN_SIZE) via HTTP/1.1 + tcp-nodelay..."

upload_one() {
  local url="$1"
  local auth_args=()
  [ -n "$TOKEN" ] && auth_args+=(-H "Authorization: Bearer $TOKEN")
  curl -sS --http1.1 --tcp-nodelay --retry 3 --retry-delay 3 \
    "${auth_args[@]}" \
    -F "file=@${FILE_PATH}" \
    "$url"
}

START_TS=$(date +%s)
RESP=$(upload_one "$BEST_URL" || true)
STATUS=$(echo "$RESP" | jq -r '.status // "error"' 2>/dev/null || echo "error")

if [ "$STATUS" != "ok" ]; then
  echo ">>> Primary server failed ($RESP), retrying via global https://upload.gofile.io/uploadfile"
  BEST_NAME="upload.gofile.io (fallback)"
  RESP=$(upload_one "https://upload.gofile.io/uploadfile")
  STATUS=$(echo "$RESP" | jq -r '.status // "error"' 2>/dev/null || echo "error")
fi

if [ "$STATUS" != "ok" ]; then
  echo "::error::Gofile upload failed: $RESP"
  exit 1
fi

END_TS=$(date +%s)
ELAPSED=$(( END_TS - START_TS ))
[ "$ELAPSED" -lt 1 ] && ELAPSED=1
UL_MBPS=$(awk "BEGIN{printf \"%.2f\", ($FSIZE / 1048576) / $ELAPSED}")

DOWNLOAD_PAGE=$(echo "$RESP" | jq -r '.data.downloadPage')
MD5=$(echo "$RESP" | jq -r '.data.md5 // "n/a"')

echo ""
echo "============================================================"
echo "  GOFILE LINK  : $DOWNLOAD_PAGE"
echo "  FILE         : $FNAME ($HUMAN_SIZE)"
echo "  MD5          : $MD5"
echo "  UPLOAD SPEED : ${UL_MBPS} MB/s (${ELAPSED}s)"
echo "  SERVER       : $BEST_NAME"
echo "============================================================"
echo ""

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  {
    echo "download_page=$DOWNLOAD_PAGE"
    echo "md5=$MD5"
    echo "human_size=$HUMAN_SIZE"
    echo "ul_speed=$UL_MBPS"
    echo "ul_time=$ELAPSED"
    echo "server_name=$BEST_NAME"
  } >> "$GITHUB_OUTPUT"
fi
