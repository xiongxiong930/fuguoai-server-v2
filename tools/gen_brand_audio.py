#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性生成内容页朗读静态 MP3，避免每次点击都走 /tts 重复计费。

输入 JSON 格式：
    [{"id": "identity-core", "text": "正文..."}, ...]

默认从容器本机 8002 调 /api/v1/tts，输出 data/brand_audio/<id>.mp3。
"""
import argparse
import json
import os
import re
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "data", "brand_audio")
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# 腾讯云 TTS 单段有长度上限，长内容按句切成小段合成后拼接 MP3。
MAX_CHUNK_CHARS = 120


def split_text(text):
    parts = re.split(r"(?<=[。！？!?；;])", text)
    chunks, buf = [], ""
    for part in parts:
        if not part:
            continue
        if len(buf) + len(part) > MAX_CHUNK_CHARS and buf:
            chunks.append(buf)
            buf = ""
        # 单句仍超长时硬切，避免上游 TextTooLong。
        while len(part) > MAX_CHUNK_CHARS:
            chunks.append(part[:MAX_CHUNK_CHARS])
            part = part[MAX_CHUNK_CHARS:]
        buf += part
    if buf:
        chunks.append(buf)
    return chunks


def synth(base_url, text, voice):
    url = base_url.rstrip("/") + "/api/v1/tts?" + urllib.parse.urlencode(
        {"text": text, "voice": voice}
    )
    last_err = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                data = resp.read()
            if len(data) < 1000:
                raise RuntimeError("audio too small: %d bytes" % len(data))
            return data
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(1)
    raise last_err


def main():
    ap = argparse.ArgumentParser(description="生成内容页静态朗读音频")
    ap.add_argument("--items", required=True, help="内容条目 JSON 文件")
    ap.add_argument("--base-url", default="http://127.0.0.1:8002")
    ap.add_argument("--voice", default="402001")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    with open(args.items, encoding="utf-8") as f:
        items = json.load(f)
    if not isinstance(items, list):
        raise SystemExit("items JSON 必须是数组")

    os.makedirs(OUT_DIR, exist_ok=True)
    ok, skipped, failed = 0, 0, []
    for item in items:
        item_id = str(item.get("id") or "")
        text = str(item.get("text") or "").strip()
        if not SAFE_ID.match(item_id) or not text:
            failed.append((item_id, "invalid id or empty text"))
            continue
        out = os.path.join(OUT_DIR, item_id + ".mp3")
        if os.path.exists(out) and not args.force:
            skipped += 1
            continue
        try:
            chunks = split_text(text)
            data = b"".join(synth(args.base_url, chunk, args.voice) for chunk in chunks)
            tmp = out + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, out)
            ok += 1
            print("OK   %-28s %d bytes" % (item_id, len(data)))
        except Exception as exc:
            failed.append((item_id, str(exc)))
            print("FAIL %-28s %s" % (item_id, exc))
        time.sleep(0.1)

    print("DONE ok=%d skipped=%d failed=%d" % (ok, skipped, len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
