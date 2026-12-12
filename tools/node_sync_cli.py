#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双活节点增量同步 CLI。

示例：
  python3 tools/node_sync_cli.py \
      --a http://127.0.0.1:8002 \
      --b https://gw-canary.fuguoai.cn/api  \
      --token "$FUGUOAI_NODE_SYNC_TOKEN"

说明：默认双向同步，最多跑 10 轮直到两边都没有新变更。
令牌也可从 FUGUOAI_NODE_SYNC_TOKEN / FUGUOAI_ADMIN_TOKEN 环境变量读取。
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def _request(method, base, path, token, payload=None):
    url = base.rstrip("/") + path
    data = None
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code} {url}: {body[:500]}")
    try:
        parsed = json.loads(body)
    except Exception:
        raise RuntimeError(f"非 JSON 响应 {url}: {body[:500]}")
    if not parsed.get("ok"):
        raise RuntimeError(f"接口失败 {url}: {parsed}")
    return parsed.get("data")


def _status(base, token):
    return _request("GET", base, "/api/v1/node-sync/status", token)


def _sync_direction(src, dst, src_node, dst_node, token, limit):
    peer = urllib.parse.quote(src_node, safe="")
    cursor = int(
        _request("GET", dst, f"/api/v1/node-sync/cursor?peer_node={peer}", token).get(
            "cursor", 0
        )
    )
    qs = urllib.parse.urlencode(
        {"since": cursor, "limit": limit, "exclude_node": dst_node}
    )
    batch = _request("GET", src, f"/api/v1/node-sync/changes?{qs}", token)
    changes = batch.get("changes") or []
    result = {
        "from": src_node,
        "to": dst_node,
        "cursor_before": cursor,
        "fetched": len(changes),
        "cursor_after": batch.get("cursor", cursor),
    }
    if not changes:
        result["applied"] = 0
        result["skipped"] = 0
        return result
    applied = _request(
        "POST", dst, "/api/v1/node-sync/changes", token, {"changes": changes}
    )
    _request(
        "POST",
        dst,
        "/api/v1/node-sync/cursor",
        token,
        {"peer_node": src_node, "cursor": batch["cursor"]},
    )
    result.update(applied)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--a", required=True, help="节点 A 的 8002 地址，如 http://127.0.0.1:8002")
    parser.add_argument("--b", required=True, help="节点 B 的 8002 地址，如 https://gw-canary.fuguoai.cn/api")
    parser.add_argument("--token", default=None, help="同步令牌；不传则读环境变量")
    parser.add_argument("--direction", choices=["both", "a2b", "b2a"], default="both")
    parser.add_argument("--limit", type=int, default=500, help="单批变更条数")
    parser.add_argument("--rounds", type=int, default=10, help="最多同步轮数")
    parser.add_argument("--seed", action="store_true", help="先把两边存量数据播种进 changelog")
    args = parser.parse_args()

    token = (args.token or os.environ.get("FUGUOAI_NODE_SYNC_TOKEN")
             or os.environ.get("FUGUOAI_ADMIN_TOKEN") or "").strip()
    if not token:
        print("缺少同步令牌：--token 或 FUGUOAI_NODE_SYNC_TOKEN", file=sys.stderr)
        sys.exit(2)

    try:
        info_a = _status(args.a, token)
        info_b = _status(args.b, token)
        node_a = info_a["node_id"]
        node_b = info_b["node_id"]
        seeded = None
        if args.seed:
            seeded = {
                "a": _request("POST", args.a, "/api/v1/node-sync/seed", token, {}),
                "b": _request("POST", args.b, "/api/v1/node-sync/seed", token, {}),
            }
        rounds = []
        for i in range(max(1, args.rounds)):
            results = []
            if args.direction in ("both", "a2b"):
                results.append(
                    _sync_direction(args.a, args.b, node_a, node_b, token, args.limit)
                )
            if args.direction in ("both", "b2a"):
                results.append(
                    _sync_direction(args.b, args.a, node_b, node_a, token, args.limit)
                )
            rounds.append(results)
            if all(r.get("fetched", 0) == 0 for r in results):
                break
        print(json.dumps({
            "ok": True,
            "node_a": node_a,
            "node_b": node_b,
            "seeded": seeded,
            "rounds": rounds,
        }, ensure_ascii=False, indent=2))
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
