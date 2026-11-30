#!/usr/bin/env python3
"""
Resolve & download Gofile links using headless Chromium (Playwright) to handle
Gofile's obfuscated wt.obf.js token, then download at max speed via aria2c (16x).

Supports both:
  - https://gofile.io/d/<content_id>
  - https://store*.gofile.io/download/web/<uuid>/<filename> (follows redirect to webpage)
"""

import argparse
import os
import re
import subprocess
import sys
import time
from playwright.sync_api import sync_playwright


def resolve_gofile(url: str):
    captured = {"data": None, "token": None, "ua": None, "direct_links": []}
    profile_dir = "/tmp/gofile_pw_profile"
    os.makedirs(profile_dir, exist_ok=True)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            profile_dir,
            headless=True,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.route("**/*a-ads*", lambda route: route.abort())

        def on_request(req):
            if "api.gofile.io" in req.url:
                auth = req.headers.get("authorization", "")
                if auth.startswith("Bearer "):
                    captured["token"] = auth.split("Bearer ", 1)[1].strip()
                if req.headers.get("user-agent"):
                    captured["ua"] = req.headers["user-agent"]

        def on_response(resp):
            if "api.gofile.io/contents/" in resp.url and resp.status == 200:
                try:
                    body = resp.json()
                    if body.get("status") == "ok" and "data" in body:
                        captured["data"] = body["data"]
                except Exception:
                    pass

        page.on("request", on_request)
        page.on("response", on_response)

        for attempt in range(3):
            print(f"[gofile_fetch] Opening {url} in headless Chromium (attempt {attempt + 1}/3)...", flush=True)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                print(f"[gofile_fetch] goto warning: {e}", flush=True)

            for _ in range(60):
                if captured["data"] is not None:
                    break
                page.wait_for_timeout(500)
            if captured["data"] is not None:
                break
            time.sleep(2)

        if not captured["token"]:
            for c in ctx.cookies():
                if c.get("name") == "accountToken":
                    captured["token"] = c.get("value")
                    break
        if not captured["token"]:
            try:
                captured["token"] = page.evaluate("() => localStorage.getItem('accountToken') || ''")
            except Exception:
                pass
        if not captured["ua"]:
            captured["ua"] = page.evaluate("() => navigator.userAgent")

        ctx.close()

    if not captured["token"]:
        raise RuntimeError(f"Failed to obtain Gofile accountToken for {url}")

    files = []
    if captured["data"]:
        data = captured["data"]
        if data.get("type") == "file" and data.get("link"):
            files = [data]
        else:
            children = data.get("children") or data.get("contents") or {}
            files = [
                item
                for item in children.values()
                if isinstance(item, dict) and (item.get("type") == "file" or "link" in item)
            ]

    # Fallback: if user passed a direct store*.gofile.io/download/web/... URL and API returned empty
    if not files and "/download/web/" in url:
        fname = os.path.basename(url.split("?", 1)[0]) or "super.img"
        files = [{"name": fname, "link": url, "size": 0}]

    if not files:
        raise RuntimeError(f"No downloadable files found at Gofile URL: {url}")

    # Pick largest file first
    files.sort(key=lambda x: int(x.get("size") or 0), reverse=True)
    return files, captured["token"], captured["ua"]


def main():
    parser = argparse.ArgumentParser(description="Resolve & download Gofile file via Playwright + aria2c")
    parser.add_argument("url", help="Gofile URL (gofile.io/d/... or store*.gofile.io/download/web/...)")
    parser.add_argument("out_dir", help="Output directory")
    parser.add_argument("-o", "--output-name", default="", help="Optional output filename override")
    args = parser.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    files, token, ua = resolve_gofile(args.url)
    target = files[0]
    fname = args.output_name or target["name"]
    link = target["link"]
    size = int(target.get("size") or 0)
    print(f"[gofile_fetch] Downloading {fname} ({size} bytes) from {link}", flush=True)

    cmd = [
        "aria2c",
        "-x", "16", "-s", "16", "-j", "16", "-k", "1M",
        "--min-split-size=1M",
        "--file-allocation=none",
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--max-tries=8", "--retry-wait=3",
        "--summary-interval=15",
        "--console-log-level=notice",
        f"--header=Cookie: accountToken={token}",
        f"--header=User-Agent: {ua}",
        "--header=Referer: https://gofile.io/",
        "--header=Origin: https://gofile.io",
        "-d", args.out_dir,
        "-o", fname,
        link,
    ]
    subprocess.run(cmd, check=True)
    dest = os.path.join(args.out_dir, fname)
    print(f"[gofile_fetch] Downloaded OK: {dest} ({os.path.getsize(dest)} bytes)", flush=True)


if __name__ == "__main__":
    main()
