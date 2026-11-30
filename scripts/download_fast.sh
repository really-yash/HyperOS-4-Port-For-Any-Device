#!/usr/bin/env bash
# Ultra-fast multi-source downloader for GitHub Actions runners
# Supports: Direct HTTP/HTTPS, SourceForge (with mirror redirect resolution),
# Google Drive, PixelDrain, MediaFire, Gofile, MEGA, Torrent/Magnet.

set -euo pipefail

URL="${1:?Usage: download_fast.sh <url> <out_dir> [output_filename] [fallback_url]}"
OUT_DIR="${2:?Usage: download_fast.sh <url> <out_dir> [output_filename] [fallback_url]}"
OUT_NAME="${3:-}"
FALLBACK_URL="${4:-}"

mkdir -p "$OUT_DIR"
cd "$OUT_DIR"

UA="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

resolve_sourceforge() {
  local sf_url="$1"
  local final_url=""
  # SourceForge /download links redirect through downloads.sourceforge.net -> mirror.dl.sourceforge.net
  final_url=$(curl -fsSLI -A "$UA" --max-time 30 -o /dev/null -w '%{url_effective}' "$sf_url" 2>/dev/null || true)
  if [[ -n "$final_url" && "$final_url" == http* ]]; then
    echo "$final_url"
  else
    echo "$sf_url"
  fi
}

aria2_fast() {
  local target_url="$1"
  local extra_args=()
  [ -n "$OUT_NAME" ] && extra_args+=(-o "$OUT_NAME")

  aria2c \
    --user-agent="$UA" \
    -x 16 -s 16 -j 16 -k 1M \
    --min-split-size=1M \
    --file-allocation=none \
    --max-tries=5 --retry-wait=2 \
    --connect-timeout=20 --timeout=90 \
    --allow-overwrite=true \
    --auto-file-renaming=false \
    --content-disposition-default-utf8=true \
    --summary-interval=15 \
    --console-log-level=notice \
    "${extra_args[@]}" \
    "$target_url"
}

curl_fast() {
  local target_url="$1"
  if [ -n "$OUT_NAME" ]; then
    curl -fL --retry 5 --retry-delay 2 --tcp-nodelay -A "$UA" -o "$OUT_NAME" "$target_url"
  else
    curl -fL --retry 5 --retry-delay 2 --tcp-nodelay -A "$UA" -J -O "$target_url"
  fi
}

download_gofile() {
  local gf_url="$1"
  local content_id
  content_id=$(echo "$gf_url" | sed -nE 's|.*gofile\.io/d/([A-Za-z0-9]+).*|\1|p')
  if [ -z "$content_id" ]; then
    echo "::error::Invalid Gofile URL: $gf_url"
    return 1
  fi
  echo ">>> Creating guest Gofile token for $content_id..."
  local token
  token=$(curl -fsSL -X POST "https://api.gofile.io/accounts" | jq -r '.data.token // empty')
  if [ -z "$token" ]; then
    echo "::error::Failed to obtain Gofile guest token"
    return 1
  fi
  local wt
  wt=$(curl -fsSL "https://gofile.io/dist/js/config.js" | grep -oE 'wt\s*[:=]\s*["'\''][^"'\'']+["'\'']' | head -n1 | sed -E 's/.*["'\'']([^"'\'']+)["'\''].*/\1/' || echo "4fd6sg89d7s6")
  local resp
  resp=$(curl -fsSL -H "Authorization: Bearer $token" -H "X-Website-Token: $wt" "https://api.gofile.io/contents/${content_id}?wt=${wt}")
  local link fname
  link=$(echo "$resp" | jq -r '[.data.children[] | select(.type=="file")] | sort_by(-.size) | .[0].link // empty')
  fname=$(echo "$resp" | jq -r '[.data.children[] | select(.type=="file")] | sort_by(-.size) | .[0].name // empty')
  if [ -z "$link" ]; then
    echo "::error::Failed to resolve Gofile direct link (response: $resp)"
    return 1
  fi
  local target_name="${OUT_NAME:-$fname}"
  echo ">>> Resolved Gofile file: $target_name"
  aria2c -x 16 -s 16 -k 1M --file-allocation=none --allow-overwrite=true \
    --header="Cookie: accountToken=${token}" \
    --header="User-Agent: ${UA}" \
    --header="Referer: https://gofile.io/" \
    -o "$target_name" "$link"
}

download_gdrive() {
  local gd_url="$1"
  local cookie_file="${TMPDIR:-/tmp}/gdrive_cookies_$$.txt"
  trap 'rm -f "$cookie_file"' RETURN

  # Extract Google Drive file ID from any URL format:
  # - drive.usercontent.google.com/download?id=FILE_ID&...
  # - drive.google.com/file/d/FILE_ID/view
  # - drive.google.com/uc?id=FILE_ID&export=download
  # - drive.google.com/open?id=FILE_ID
  local file_id
  file_id=$(python3 -c '
import re, sys, urllib.parse
u = sys.argv[1]
q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
if "id" in q and q["id"]:
    print(q["id"][0])
    sys.exit(0)
m = re.search(r"/d/([A-Za-z0-9_-]{10,})", u)
if m:
    print(m.group(1))
' "$gd_url")

  echo ">>> Google Drive File ID: ${file_id:-unknown}"

  local direct_url=""
  local detected_name=""

  probe_gdrive_direct() {
    local test_url="$1"
    local hdrs
    hdrs=$(curl -fsSLI -A "$UA" --max-time 25 "$test_url" 2>/dev/null || true)
    local ctype
    ctype=$(echo "$hdrs" | grep -i '^content-type:' | tail -n1 | tr -d '\r')
    if [ -n "$ctype" ] && ! echo "$ctype" | grep -qi 'text/html'; then
      direct_url="$test_url"
      detected_name=$(echo "$hdrs" | grep -i '^content-disposition:' | tail -n1 | sed -nE 's/.*filename="?([^";\r\n]+)"?.*/\1/p' | tr -d '\r' || true)
      return 0
    fi
    return 1
  }

  # 1. Try exact usercontent URL first (if provided)
  if [[ "$gd_url" == *"drive.usercontent.google.com"* ]]; then
    probe_gdrive_direct "$gd_url" || true
  fi

  # 2. Try fresh canonical confirm=t usercontent URL (works even if old uuid/at token expired!)
  if [ -z "$direct_url" ] && [ -n "$file_id" ]; then
    probe_gdrive_direct "https://drive.usercontent.google.com/download?id=${file_id}&export=download&confirm=t" || true
  fi

  # 3. Parse Google Drive HTML virus-scan confirmation form (<form id="download-form">)
  if [ -z "$direct_url" ] && [ -n "$file_id" ]; then
    echo ">>> Parsing Google Drive confirmation webpage..."
    local html_file="${TMPDIR:-/tmp}/gdrive_page_$$.html"
    curl -fsSL -A "$UA" -c "$cookie_file" --max-time 30 \
      "https://drive.usercontent.google.com/download?id=${file_id}&export=download" \
      -o "$html_file" 2>/dev/null || \
    curl -fsSL -A "$UA" -c "$cookie_file" --max-time 30 \
      "https://drive.google.com/uc?export=download&id=${file_id}" \
      -o "$html_file" 2>/dev/null || true

    if [ -s "$html_file" ]; then
      direct_url=$(python3 -c '
import html, re, sys, urllib.parse
text = open(sys.argv[1], encoding="utf-8", errors="ignore").read()
m_form = re.search(r"<form[^>]+id=[\"'\'']download-form[\"'\''][^>]+action=[\"'\'']([^\"'\'']+)[\"'\'']", text, re.I)
if not m_form:
    m_form = re.search(r"<form[^>]+action=[\"'\'']([^\"'\'']*drive\.usercontent\.google\.com/download[^\"'\'']*)[\"'\'']", text, re.I)
if m_form:
    action = html.unescape(m_form.group(1))
    inputs = dict(re.findall(r"<input[^>]+type=[\"'\'']hidden[\"'\''][^>]+name=[\"'\'']([^\"'\'']+)[\"'\''][^>]+value=[\"'\'']([^\"'\'']*)[\"'\'']", text, re.I))
    if not inputs:
        inputs = dict(re.findall(r"name=[\"'\'']([^\"'\'']+)[\"'\''][^>]+value=[\"'\'']([^\"'\'']*)[\"'\'']", text, re.I))
    parsed = urllib.parse.urlparse(action)
    q = urllib.parse.parse_qs(parsed.query)
    for k, v in inputs.items():
        q[k] = [html.unescape(v)]
    new_query = urllib.parse.urlencode({k: v[0] for k, v in q.items()})
    print(urllib.parse.urlunparse(parsed._replace(query=new_query)))
' "$html_file" || true)
    fi
    rm -f "$html_file"
  fi

  local target_name="${OUT_NAME:-${detected_name:-}}"
  if [ -n "$direct_url" ]; then
    echo ">>> Resolved Google Drive direct stream${target_name:+ (filename: $target_name)} — downloading via aria2c (16x)..."
    local extra_args=()
    [ -n "$target_name" ] && extra_args+=(-o "$target_name")
    [ -s "$cookie_file" ] && extra_args+=(--load-cookies="$cookie_file")

    aria2c \
      --user-agent="$UA" \
      -x 16 -s 16 -j 16 -k 1M \
      --min-split-size=1M \
      --file-allocation=none \
      --max-tries=5 --retry-wait=2 \
      --connect-timeout=20 --timeout=90 \
      --allow-overwrite=true \
      --auto-file-renaming=false \
      --content-disposition-default-utf8=true \
      --summary-interval=15 \
      --console-log-level=notice \
      "${extra_args[@]}" \
      "$direct_url" && return 0

    echo ">>> aria2c failed on Google Drive stream; falling back to curl..."
    rm -rf "$OUT_DIR"/*
    local curl_args=(-fL --retry 5 --retry-delay 2 --tcp-nodelay -A "$UA")
    [ -s "$cookie_file" ] && curl_args+=(-b "$cookie_file")
    if [ -n "$target_name" ]; then
      curl "${curl_args[@]}" -o "$target_name" "$direct_url" && return 0
    else
      curl "${curl_args[@]}" -J -O "$direct_url" && return 0
    fi
  fi

  # 4. Final fallback: install and use gdown
  echo ">>> Direct Google Drive stream failed; falling back to gdown..."
  if ! command -v gdown >/dev/null 2>&1; then
    command -v pip3 >/dev/null 2>&1 || (sudo apt-get update -qq && sudo apt-get install -y --no-install-recommends -qq python3-pip)
    python3 -m pip install -q --break-system-packages gdown
  fi
  if [ -n "$OUT_NAME" ]; then
    gdown --fuzzy "$gd_url" -O "$OUT_NAME"
  else
    gdown --fuzzy "$gd_url"
  fi
}

download_single() {
  local src="$1"
  rm -f "$OUT_DIR"/*.aria2

  if [[ "$src" == *"drive.google.com"* || "$src" == *"drive.usercontent.google.com"* ]]; then
    echo ">>> Detected Google Drive link"
    download_gdrive "$src"

  elif [[ "$src" == *"mega.nz"* || "$src" == *"mega.co.nz"* ]]; then
    echo ">>> Detected MEGA link"
    command -v megadl >/dev/null 2>&1 || (sudo apt-get update -qq && sudo apt-get install -y -qq megatools)
    megadl "$src"

  elif [[ "$src" == *"pixeldrain.com/u/"* ]]; then
    local pd_id direct_url
    pd_id=$(echo "$src" | sed -E 's|.*pixeldrain\.com/u/([A-Za-z0-9_-]+).*|\1|')
    direct_url="https://pixeldrain.com/api/file/${pd_id}?download"
    echo ">>> Detected PixelDrain link -> $direct_url"
    aria2_fast "$direct_url" || curl_fast "$direct_url"

  elif [[ "$src" == *"mediafire.com/file/"* ]]; then
    echo ">>> Detected MediaFire link — resolving direct URL"
    local direct_url
    direct_url=$(curl -sL -A "$UA" "$src" | grep -oE 'https://download[0-9]*\.mediafire\.com/[^"'\'' ]+' | head -n 1 || true)
    [ -n "$direct_url" ] || { echo "::error::Failed to resolve MediaFire URL"; return 1; }
    aria2_fast "$direct_url" || curl_fast "$direct_url"

  elif [[ "$src" == *"gofile.io/d/"* ]]; then
    echo ">>> Detected Gofile link"
    download_gofile "$src"

  elif [[ "$src" == *"sourceforge.net/projects/"* || "$src" == *"downloads.sourceforge.net"* ]]; then
    echo ">>> Detected SourceForge link — resolving fastest mirror..."
    local resolved
    resolved=$(resolve_sourceforge "$src")
    echo ">>> Mirror URL: $resolved"
    aria2_fast "$resolved" || { rm -rf "$OUT_DIR"/*; curl_fast "$resolved"; }

  elif [[ "$src" == magnet:* || "$src" == *.torrent ]]; then
    echo ">>> Detected Torrent/Magnet link"
    aria2c --seed-time=0 -x 16 -s 16 --file-allocation=none --bt-max-peers=100 --enable-dht=true "$src"

  else
    echo ">>> Direct high-speed download via aria2c (16 connections)"
    aria2_fast "$src" || {
      echo ">>> aria2c failed, trying curl fallback..."
      rm -rf "$OUT_DIR"/*
      curl_fast "$src"
    }
  fi
}

START_TS=$(date +%s)

if ! download_single "$URL"; then
  if [ -n "$FALLBACK_URL" ]; then
    echo ">>> Primary URL failed (e.g. expired mirror token). Switching to canonical fallback URL..."
    rm -rf "$OUT_DIR"/*
    download_single "$FALLBACK_URL"
  else
    echo "::error::Download failed for $URL"
    exit 1
  fi
fi

find "$OUT_DIR" -name "*.aria2" -delete

# Verify downloaded file is non-empty and not a tiny HTML error page
DL_FILE=$(find "$OUT_DIR" -maxdepth 2 -type f -printf '%s %p\n' | sort -nr | head -n1 | cut -d' ' -f2-)
if [ -z "$DL_FILE" ] || [ ! -f "$DL_FILE" ]; then
  echo "::error::No file found in $OUT_DIR after download!"
  exit 1
fi

FSIZE=$(stat -c%s "$DL_FILE")
if [ "$FSIZE" -lt 1048576 ]; then
  echo "::warning::Downloaded file is suspiciously small ($FSIZE bytes). Checking fallback..."
  if [ -n "$FALLBACK_URL" ]; then
    rm -rf "$OUT_DIR"/*
    download_single "$FALLBACK_URL"
    DL_FILE=$(find "$OUT_DIR" -maxdepth 2 -type f -printf '%s %p\n' | sort -nr | head -n1 | cut -d' ' -f2-)
    FSIZE=$(stat -c%s "$DL_FILE")
  fi
fi

if [ "$FSIZE" -lt 1048576 ]; then
  echo "::error::Downloaded file is too small ($FSIZE bytes) — likely an expired link or HTML error page!"
  head -c 512 "$DL_FILE" || true
  exit 1
fi

if [ -n "$OUT_NAME" ] && [ "$(basename "$DL_FILE")" != "$OUT_NAME" ]; then
  mv "$DL_FILE" "$OUT_DIR/$OUT_NAME"
  DL_FILE="$OUT_DIR/$OUT_NAME"
fi

END_TS=$(date +%s)
ELAPSED=$(( END_TS - START_TS ))
[ "$ELAPSED" -lt 1 ] && ELAPSED=1
MBPS=$(awk "BEGIN{printf \"%.2f\", ($FSIZE / 1048576) / $ELAPSED}")
HUMAN=$(numfmt --to=iec-i --suffix=B "$FSIZE")

echo ">>> Download complete: $DL_FILE ($HUMAN in ${ELAPSED}s @ ${MBPS} MB/s)"
