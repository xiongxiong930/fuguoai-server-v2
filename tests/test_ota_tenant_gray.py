#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OTA 租户隔离 + 灰度白名单 + 下载端口错配回归测试（12-16）。

覆盖：
  1. 下载 URL 用 http_port(8002)，不再借 vision_explain(:8000) —— 治端口错配 bug
  2. 显式 ota.download_base 优先
  3. 租户目录选包优先、根目录 default 兜底、未映射行为不变
  4. 灰度白名单：默认空名单=全放行(零行为变化)，有名单时仅命中设备给固件
  5. 租户目录名防穿越（../、斜杠、空格一律拒绝）
  6. _firmware_files 对 tenant 子目录的 rel 前缀正确
用法：python3 tests/test_ota_tenant_gray.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fuguoai_core.api.ota_handler import (
    OTAHandler,
    _firmware_download_base,
    _firmware_files,
    _tenant_dir,
)

_results = []


def check(name, cond, detail=""):
    _results.append((name, bool(cond)))
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail else ""))


def main():
    # ---- 1) 下载基址端口 ----
    cfg_8000 = {
        "server": {"http_port": 8002, "vision_explain": "http://gw.fuguoai.cn:8000/mcp/vision/explain"},
    }
    base = _firmware_download_base(cfg_8000)
    check("下载基址用 http_port=8002（非 vision 的8000）",
          base == "http://gw.fuguoai.cn:8002", f"实际 {base}")

    # 显式 download_base 优先
    cfg_explicit = dict(cfg_8000)
    cfg_explicit["ota"] = {"download_base": "https://cdn.example.com/fw/"}
    check("显式 download_base 优先且去尾斜杠",
          _firmware_download_base(cfg_explicit) == "https://cdn.example.com/fw",
          _firmware_download_base(cfg_explicit))

    # 模板占位时不误用
    cfg_tpl = {"server": {"http_port": 8002, "vision_explain": "http://你的域名:8000/mcp/vision/explain"}}
    b2 = _firmware_download_base(cfg_tpl)
    check("模板占位不产生坏 URL", ":8002" in b2 and "你的" not in b2, b2)

    # ---- 2) 租户名防穿越 ----
    check("租户名 hepingli 合法", _tenant_dir("hepingli") == "hepingli")
    check("租户名 ../etc 被拒", _tenant_dir("../etc") == "")
    check("租户名带斜杠被拒", _tenant_dir("a/b") == "")
    check("租户名带空格被拒", _tenant_dir("a b") == "")
    check("default 视为可映射名（调用方转空）", _tenant_dir("default") == "default")

    # ---- 3) 固件目录扫描（临时目录）----
    with tempfile.TemporaryDirectory() as td:
        # 根目录通用包
        with open(os.path.join(td, "wha103_2.4.0.bin"), "wb") as f:
            f.write(b"\xe9root")
        with open(os.path.join(td, "wha103_2.3.10.bin"), "wb") as f:
            f.write(b"\xe9root2")
        # 租户专属包（更高版本）
        os.makedirs(os.path.join(td, "hepingli"))
        with open(os.path.join(td, "hepingli", "wha103_2.5.0.bin"), "wb") as f:
            f.write(b"\xe9hp")

        root_files = _firmware_files(td)
        hb_files = _firmware_files(td, "hepingli")
        check("根目录按版本降序", [v for v, _ in root_files["wha103"]] == ["2.4.0", "2.3.10"],
              str(root_files))
        check("租户目录 rel 带前缀",
              hb_files["wha103"][0][1] == "hepingli/wha103_2.5.0.bin",
              str(hb_files))

        # 构造 handler，塞入缓存
        h = OTAHandler(cfg_8000)
        h.bin_dir = td
        h._firmware_cache["files_by_dir"] = {"": root_files, "hepingli": hb_files}
        h._firmware_cache["updated_at"] = 9999999999  # 阻止 reload 覆盖

        # 无租户 → 根目录最高 2.4.0，URL 用 8002
        v, url = h._pick_firmware_url("wha103", "2.3.9")
        check("无租户选根目录 2.4.0", v == "2.4.0", v)
        check("URL 端口 8002 + 根文件名",
              url == "http://gw.fuguoai.cn:8002/fuguoai/ota/download/wha103_2.4.0.bin", url)

        # 租户 → 专属 2.5.0 优先，URL 带 tenant 子路径
        v, url = h._pick_firmware_url("wha103", "2.3.9", "hepingli")
        check("租户选专属 2.5.0（优先于根2.4.0）", v == "2.5.0", v)
        check("URL 带租户子路径",
              url.endswith("/fuguoai/ota/download/hepingli/wha103_2.5.0.bin"), url)

        # 租户无专属包 → 回落根目录
        v, url = h._pick_firmware_url("wha103", "2.3.9", "other_tenant")
        check("租户无专属包回落根目录", v == "2.4.0" and "wha103_2.4.0.bin" in url, f"{v} {url}")

        # 已是最新 → 无更新
        v, url = h._pick_firmware_url("wha103", "2.5.0", "hepingli")
        check("已是最新不给 url", v == "2.5.0" and url == "", f"{v} {url}")

        # 灰度未命中 → 不给固件
        v, url = h._pick_firmware_url("wha103", "2.3.9", "hepingli", gray_ok=False)
        check("灰度未命中不给 url", v == "2.3.9" and url == "", f"{v} {url}")

    # ---- 4) 租户+灰度判定 ----
    cfg_gray = {
        "server": {"http_port": 8002},
        "ota": {"gray_devices": ["D1"]},
        "BrandKB": {"device_tenant_map": {"D2": "hepingli"}},
    }
    hg = OTAHandler(cfg_gray)

    # 无 ota.gray_devices → 全放行（零行为变化）
    cfg_open = {"server": {"http_port": 8002}}
    check("空白名单全放行(tenant空)",
          OTAHandler(cfg_open)._tenant_and_gray("ANY") == ("", True))

    t, gray = hg._tenant_and_gray("D1")
    check("白名单命中→放行、无租户映射", (t, gray) == ("", True), f"{t} {gray}")
    t, gray = hg._tenant_and_gray("D2")
    check("非白名单→拒固件、租户=hepingli", (t, gray) == ("hepingli", False), f"{t} {gray}")

    # 固件 OTA 头的小写带冒号 MAC 必须与小程序侧大写无冒号收敛到同一设备
    cfg_mac = {
        "server": {"http_port": 8002},
        "ota": {"gray_devices": ["F85B1B50D960"]},
        "BrandKB": {"device_tenant_map": {"f85b1b50d960": "hepingli"}},
    }
    hm = OTAHandler(cfg_mac)
    t, gray = hm._tenant_and_gray("f8:5b:1b:50:d9:60")
    check("小写带冒号MAC归一化后命中灰度与租户", (t, gray) == ("hepingli", True), f"{t} {gray}")
    t, gray = hm._tenant_and_gray("F8:5B:1B:50:D9:60")
    check("大写带冒号MAC归一化后命中灰度与租户", (t, gray) == ("hepingli", True), f"{t} {gray}")

    # default 映射转空
    cfg_def = {"server": {"http_port": 8002}, "BrandKB": {"device_tenant_map": {"D3": "default"}}}
    check("default 映射转空目录", OTAHandler(cfg_def)._tenant_and_gray("D3") == ("", True))

    # ---- 5) 租户级灰度 gray_tenants（12-19）----
    # 租户名单命中 → 该租户所有设备放行，无需逐台登记 device_id
    cfg_gt = {
        "server": {"http_port": 8002},
        "ota": {"gray_tenants": ["hepingli"]},
        "BrandKB": {"device_tenant_map": {"D-HP": "hepingli", "D-OTHER": "other"}},
    }
    hgt = OTAHandler(cfg_gt)
    t, gray = hgt._tenant_and_gray("D-HP")
    check("租户级灰度命中→放行(hepingli所有设备)", (t, gray) == ("hepingli", True), f"{t} {gray}")
    t, gray = hgt._tenant_and_gray("D-OTHER")
    check("租户级灰度未命中→拒固件", (t, gray) == ("other", False), f"{t} {gray}")
    t, gray = hgt._tenant_and_gray("D-UNMAPPED")
    check("未映射设备(default)在租户灰度开启时被拒", (t, gray) == ("", False), f"{t} {gray}")

    # 设备级与租户级「或」关系：两个名单都在，命中任一即放行
    cfg_both = {
        "server": {"http_port": 8002},
        "ota": {"gray_devices": ["D-DEV"], "gray_tenants": ["hepingli"]},
        "BrandKB": {"device_tenant_map": {"D-HP": "hepingli", "D-OTHER": "other"}},
    }
    hb = OTAHandler(cfg_both)
    check("或关系:设备命中放行", hb._tenant_and_gray("D-DEV")[1] is True)
    check("或关系:租户命中放行", hb._tenant_and_gray("D-HP")[1] is True)
    check("或关系:都不命中拒绝", hb._tenant_and_gray("D-OTHER")[1] is False)

    # 两个名单都空 → 全放行（零行为变化，回归保护）
    check("两名单都空→全放行", OTAHandler({"server": {"http_port": 8002}, "ota": {"gray_devices": [], "gray_tenants": []}})._tenant_and_gray("ANY")[1] is True)

    failed = [n for n, ok in _results if not ok]
    if failed:
        print(f"\n❌ {len(failed)}/{len(_results)} 用例失败:")
        for n in failed:
            print(f"   - {n}")
    else:
        print(f"\n✅ 全部 {len(_results)} 个 OTA 租户/灰度/端口用例通过")
    return failed


def test_ota_tenant_gray_regression():
    """接进 pytest 全量集，避免这份回归只有手动跑才生效。"""
    assert not main()


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
