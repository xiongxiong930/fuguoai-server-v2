"""固件 OTA 与接入配置下发（复果自研实现）。

设备在启动时向本接口上报自身型号与当前固件版本；服务端据此在 ``data/bin`` 中
查找更高版本的固件，并把下载地址、WebSocket / MQTT 接入配置一并发回。GET 用于
健康探测与下载入口暴露；``/download`` 负责安全地流式返回固件文件。

本文件为复果独立实现：仅对外契约（响应 JSON 结构、请求头字段名、MQTT topic、
下载安全校验）与既有设备固件保持一致，内部实现、命名与注释均为复果自有。
"""
import base64
import glob
import hashlib
import hmac
import json
import os
import re
import time
from typing import Dict, List, Optional, Tuple

from aiohttp import web

from fuguoai_core.api.base_handler import BaseHandler
from fuguoai_core.auth import AuthManager
from fuguoai_core.utils.util import get_local_ip, get_vision_url, normalize_device_id

LOG = __name__


# ---------------------------------------------------------------------------
# 纯函数工具（复果自有实现）
# ---------------------------------------------------------------------------
def _only_filename(path: str) -> str:
    """防目录穿越：只保留最后一段文件名。"""
    return os.path.basename(path)


def _tenant_dir(tenant: str) -> str:
    """租户名 → 安全的固件子目录名；非法/空返回空串（走根目录兼容 default）。

    租户名来自 device_tenant_store / device_tenant_map，正常是 hepingli 这类
    标识符。这里白名单校验，杜绝 `../` 穿越到 data/bin 之外。
    """
    t = str(tenant or "").strip()
    return t if re.match(r"^[A-Za-z0-9_\-]+$", t) else ""


def _firmware_download_base(config: dict) -> str:
    """构造固件下载基址（公网可达）。

    历史 bug：曾借 vision_explain 拼 URL，但 vision_explain 配在 :8000，
    而 OTA 下载路由实际挂 http_port(8002) → 设备拿到错误端口下载失败。
    现改为显式基址配置优先；未配置时从 vision_explain 取 scheme://host，
    端口强制换成 http_port。本机 IP 场景保持原样（仅模板占位时）。
    """
    ota = config.get("ota") or {}
    base = str(ota.get("download_base") or "").strip()
    if base and "你的" not in base and "placeholder" not in base.lower():
        return base.rstrip("/")
    server = config.get("server", {}) or {}
    port = int(server.get("http_port", 8002))
    vision = get_vision_url(config) or ""
    host = ""
    scheme = "http"
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(vision)
        host = parts.hostname or ""
        scheme = parts.scheme or "http"
    except Exception:  # noqa: BLE001
        host = ""
    if not host:
        host = get_local_ip()
    return f"{scheme}://{host}:{port}"


def _version_tuple(version: str) -> Tuple[int, ...]:
    """把版本串解析为可比的数值元组；非数字段忽略。"""
    digits = re.findall(r"\d+", version or "")
    return tuple(int(part) for part in digits) if digits else (0,)


def _version_greater(candidate: str, current: str) -> bool:
    """数值字典序比较 candidate 是否严格大于 current（长度不齐时短侧补 0）。"""
    a, b = _version_tuple(candidate), _version_tuple(current)
    width = max(len(a), len(b))
    for i in range(width):
        x = a[i] if i < len(a) else 0
        y = b[i] if i < len(b) else 0
        if x != y:
            return x > y
    return False


def _firmware_files(bin_dir: str, subdir: str = "") -> Dict[str, List[Tuple[str, str]]]:
    """扫描 bin 目录，按 ``{model}_{version}.bin`` 命名归并，每个型号按版本降序。

    subdir 非空时扫 ``bin_dir/subdir/*.bin``（租户专属固件目录）；返回元组的
    第二项是相对 HTTP 根的文件名（含 ``tenant/`` 前缀），供下载 URL 直接使用。
    """
    grouped: Dict[str, List[Tuple[str, str]]] = {}
    scan_dir = os.path.join(bin_dir, subdir) if subdir else bin_dir
    if not os.path.isdir(scan_dir):
        if not subdir:
            os.makedirs(bin_dir, exist_ok=True)
        return grouped
    for path in glob.glob(os.path.join(scan_dir, "*.bin")):
        fname = os.path.basename(path)
        match = re.match(r"^(.+?)_([0-9][A-Za-z0-9.\-_]*)\.bin$", fname)
        if not match:
            continue
        rel = f"{subdir}/{fname}" if subdir else fname
        grouped.setdefault(match.group(1), []).append((match.group(2), rel))
    for items in grouped.values():
        items.sort(key=lambda entry: _version_tuple(entry[0]), reverse=True)
    return grouped


def _mqtt_password(content: str, secret: str) -> str:
    """用 HMAC-SHA256 给 MQTT 密码签名，返回 urlsafe base64（失败返回空串）。"""
    try:
        digest = hmac.new(
            secret.encode("utf-8"), content.encode("utf-8"), hashlib.sha256
        ).digest()
        return base64.b64encode(digest).decode("utf-8")
    except Exception as exc:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# 处理器
# ---------------------------------------------------------------------------
class OTAHandler(BaseHandler):
    def __init__(self, config: dict):
        super().__init__(config)
        server = config.get("server", {})
        auth_cfg = server.get("auth", {})
        self.auth_enabled = bool(auth_cfg.get("enabled", False))
        self.allowed_devices = set(auth_cfg.get("allowed_devices", []))
        self.auth = AuthManager(
            secret_key=server.get("auth_key", ""),
            expire_seconds=auth_cfg.get("expire_seconds"),
        )
        self.bin_dir = os.path.join(os.getcwd(), "data", "bin")
        self._firmware_cache: Dict[str, object] = {
            "updated_at": 0,
            "ttl": int(config.get("firmware_cache_ttl", 30)),
            # 键=固件子目录名（""=根目录/default，hepingli=租户专属），值={model: [(version, rel)]}
            "files_by_dir": {},
        }
        # 响应级缓存：同设备(型号+版本)在 TTL 内复用，避免重连刷固件+日志
        self._response_cache: Dict[str, Tuple[float, dict]] = {}
        self._response_cache_ttl = int(config.get("ota_response_cache_ttl", 60))

    # -- 内部辅助 ----------------------------------------------------------
    def _reload_firmware_cache(self) -> None:
        now = int(time.time())
        cache = self._firmware_cache
        if now - int(cache.get("updated_at", 0)) < int(cache.get("ttl", 30)) and cache.get(
            "files_by_dir"
        ):
            return
        try:
            files_by_dir: Dict[str, dict] = {"": _firmware_files(self.bin_dir)}
            # 租户子目录：只收合法标识符目录，忽略隐藏/临时目录。
            if os.path.isdir(self.bin_dir):
                for name in os.listdir(self.bin_dir):
                    safe = _tenant_dir(name)
                    if safe and safe == name and os.path.isdir(os.path.join(self.bin_dir, name)):
                        files_by_dir[name] = _firmware_files(self.bin_dir, name)
            cache["files_by_dir"] = files_by_dir
            cache["updated_at"] = now
        except Exception as exc:  # noqa: BLE001
            self.logger.bind(tag=LOG).error(f"刷新固件缓存失败: {exc}")

    def _websocket_address(self, local_ip: str, port: int, device_id: str = "") -> str:
        # 双活归属分流：affinity 开启时，按设备归属返回对应节点的 WS 地址。
        # 设备只在启动/重连时拉 OTA，因此这是「新连接按容量落节点、已有连接不动」
        # 的最小改动落点，固件零改动。affinity 未开启或解析失败时回退原逻辑。
        if device_id:
            try:
                from fuguoai_core.utils.device_affinity import ws_url_for

                routed = ws_url_for(device_id)
                if routed:
                    return routed
            except Exception as exc:  # noqa: BLE001
                self.logger.bind(tag=LOG).warning(
                    f"affinity ws 解析失败，回退原地址: device={device_id} err={exc}"
                )
        server = self.config.get("server", {})
        configured = server.get("websocket", "")
        if configured and "你的" not in configured:
            return configured
        return f"ws://{local_ip}:{port}/fuguoai/v1/"

    def _pick_firmware_url(
        self, model: str, current_version: str, tenant: str = "", gray_ok: bool = True
    ) -> Tuple[str, str]:
        """返回 (chosen_version, download_url)；无更新则返回 (current_version, '')。

        - gray_ok=False（灰度白名单未命中）：一律不给固件，设备判定无更新。
        - tenant 非空：优先扫 ``data/bin/{tenant}/`` 的专属固件；未命中再回落
          根目录（default 通用包），保证老设备/未映射设备行为不变。
        - 下载 URL 用 http_port 拼，修复历史 vision_explain(:8000) 端口错配。
        """
        if not gray_ok:
            return current_version, ""
        self._reload_firmware_cache()
        files_by_dir: Dict[str, dict] = self._firmware_cache.get("files_by_dir", {}) or {}
        safe_tenant = _tenant_dir(tenant)
        # 租户目录优先，根目录兜底；顺序去重。
        dirs = []
        if safe_tenant:
            dirs.append(safe_tenant)
        dirs.append("")
        for d in dirs:
            for version, rel in files_by_dir.get(d, {}).get(model, []):
                if _version_greater(version, current_version):
                    base = _firmware_download_base(self.config)
                    return version, f"{base}/fuguoai/ota/download/{rel}"
        return current_version, ""

    def _tenant_and_gray(self, device_id: str) -> Tuple[str, bool]:
        """解析设备租户 + 灰度白名单判定。

        返回 (tenant, gray_ok)：
        - tenant 走既有 resolve_tenant_id（动态映射优先，未命中 default）。
        - 灰度默认关闭（两个名单都缺失/空）→ gray_ok=True，零行为变化；
          开启后 device_id 命中 gray_devices 或租户命中 gray_tenants 才放行，
          两者是「或」关系，其余设备判定无更新。
        """
        # 固件 OTA 头里的 Device-Id 可能是「小写带冒号」（f8:5b:...），
        # 小程序/管理端是「大写无冒号」；统一归一化后再判租户与灰度，避免
        # 同一物理设备因 ID 形态不同被误挡在灰度外或落到 default 知识库。
        normalized = normalize_device_id(device_id)
        tenant = ""
        try:
            from fuguoai_core.utils.brand_kb import resolve_tenant_id

            # 映射表历史 key 可能是原始形态（如 D2 / 大写 MAC），先查归一化；
            # resolve_tenant_id 未命中会返回 "default"，此时再回落原始 ID。
            tenant = resolve_tenant_id(self.config, normalized) or ""
            if (not tenant or tenant == "default") and normalized != device_id:
                tenant = resolve_tenant_id(self.config, device_id) or ""
        except Exception:  # noqa: BLE001
            tenant = ""
        if tenant == "default":
            tenant = ""  # default 走根目录，保持既有行为

        ota = self.config.get("ota") or {}
        gray_devices = ota.get("gray_devices") or []
        if not isinstance(gray_devices, (list, tuple, set)):
            gray_devices = []
        normalized_gray = {normalize_device_id(item) for item in gray_devices if isinstance(item, str)}
        normalized_gray.discard("")
        # 租户级灰度：名单内租户的所有设备都放行，避免逐台登记 device_id。
        # 与设备级名单是「或」关系：任一命中即放行；两者都空 = 全放行（零行为变化）。
        gray_tenants = ota.get("gray_tenants") or []
        if not isinstance(gray_tenants, (list, tuple, set)):
            gray_tenants = []
        tenant_gray = {str(x).strip() for x in gray_tenants if isinstance(x, str)}
        tenant_gray.discard("")
        has_gray = bool(normalized_gray) or bool(tenant_gray)
        device_hit = normalized in normalized_gray
        tenant_hit = bool(tenant and tenant in tenant_gray)
        gray_ok = (not has_gray) or device_hit or tenant_hit
        return tenant, bool(gray_ok)

    def _build_mqtt_section(self, device_id: str, model: str) -> Optional[dict]:
        server = self.config.get("server", {})
        gateway = server.get("mqtt_gateway")
        if not gateway:
            return None
        safe_mac = device_id.replace(":", "_")
        group = f"GID_{model}".replace(":", "_").replace(" ", "_")
        client_id = f"{group}@@@{safe_mac}@@@{safe_mac}"
        try:
            username = base64.b64encode(
                json.dumps({"ip": "unknown"}).encode("utf-8")
            ).decode("utf-8")
        except Exception:  # noqa: BLE001
            username = ""
        signature_key = server.get("mqtt_signature_key", "")
        password = _mqtt_password(f"{client_id}|{username}", signature_key) if signature_key else ""
        if not password:
            self.logger.bind(tag=LOG).warning("缺少MQTT签名密钥，密码留空")
        return {
            "endpoint": gateway,
            "client_id": client_id,
            "username": username,
            "password": password,
            "publish_topic": "device-server",
            "subscribe_topic": f"devices/p2p/{safe_mac}",
        }

    def _build_websocket_section(self, client_id: str, device_id: str, port: int) -> dict:
        token = ""
        if self.auth_enabled:
            if not self.allowed_devices or device_id in self.allowed_devices:
                token = self.auth.generate_token(client_id, device_id)
        return {
            "url": self._websocket_address(get_local_ip(), port, device_id=device_id),
            "token": token,
        }

    def _extract_model_and_version(self, headers, body: dict):
        server = self.config.get("server", {})
        model = ""
        for key in ("device-model", "device_model", "model"):
            if key in headers:
                model = (headers.get(key) or "").strip()
                break
        if not model:
            try:
                if isinstance(body.get("board"), dict):
                    model = body["board"].get("type", "")
                elif "model" in body:
                    model = body.get("model", "")
            except Exception:  # noqa: BLE001
                model = ""
        model = model or "default"

        version = ""
        for key in (
            "device-version",
            "device_version",
            "firmware-version",
            "app-version",
            "application-version",
        ):
            if key in headers:
                version = (headers.get(key) or "").strip()
                break
        if not version:
            try:
                version = body.get("application", {}).get("version", "")
            except Exception:  # noqa: BLE001
                version = ""
        version = version or "0.0.0"
        return model, version, int(server.get("port", 8000)), int(server.get("http_port", 8003))

    # -- 路由入口 ----------------------------------------------------------
    async def handle_post(self, request: web.Request) -> web.Response:
        # response 必须在 try 外预置：CancelledError 属 BaseException，不被下面的
        # `except Exception` 捕获；若只在 try/except 里赋值，取消时 finally 访问
        # 未赋值的 response 会抛 UnboundLocalError，掩盖真正的取消原因。
        response: Optional[web.Response] = None
        try:
            device_id = request.headers.get("device-id", "")
            if not device_id:
                raise ValueError("OTA请求设备ID为空")
            client_id = request.headers.get("client-id", "")
            if not client_id:
                raise ValueError("OTA请求ClientID为空")

            raw = await request.text()
            try:
                body = json.loads(raw) if raw else {}
            except Exception:  # noqa: BLE001
                body = {}

            model, version, ws_port, _http_port = self._extract_model_and_version(
                request.headers, body
            )
            server = self.config.get("server", {})

            # 租户/灰度纳入上下文：租户决定选哪个固件目录，灰度决定给不给固件。
            # 默认无映射(tenant="")+空白名单(gray_ok=True) → 与旧行为完全一致。
            tenant, gray_ok = self._tenant_and_gray(device_id)
            normalized_id = normalize_device_id(device_id)
            cache_key = f"{normalized_id}|{model}|{version}|t:{tenant}|g:{int(gray_ok)}"
            # affinity 开启时，把归属节点纳入缓存键：归属迁移/重分配后地址立即生效，
            # 不会在 60s 内继续下发旧节点地址。关闭时键不变，零行为变化。
            try:
                from fuguoai_core.utils.device_affinity import enabled as _aff_enabled, resolve as _aff_resolve
                if _aff_enabled():
                    cache_key += "|aff:" + str(_aff_resolve(normalized_id) or "none")
            except Exception:
                pass
            now = time.time()
            hit = self._response_cache.get(cache_key)
            if hit and (now - hit[0]) < self._response_cache_ttl:
                cached = dict(hit[1])
                cached["server_time"] = self._server_time(server)
                response = web.Response(
                    text=json.dumps(cached, separators=(",", ":")),
                    content_type="application/json",
                )
                self._add_cors_headers(response)
                return response

            payload = {
                "name": "复果AI",
                "server_time": self._server_time(server),
                "firmware": {"version": version, "url": ""},
            }
            mqtt = self._build_mqtt_section(device_id, model)
            if mqtt is not None:
                payload["mqtt"] = mqtt
            else:
                payload["websocket"] = self._build_websocket_section(
                    client_id, device_id, ws_port
                )

            chosen_version, url = self._pick_firmware_url(model, version, tenant, gray_ok)
            if url:
                payload["firmware"]["version"] = chosen_version
                payload["firmware"]["url"] = url

            self.logger.bind(tag=LOG).info(
                f"[ota-check] device={device_id} normalized={normalized_id} "
                f"client={client_id} model={model} version={version} "
                f"tenant={tenant or '-'} gray={int(gray_ok)} "
                f"chosen={chosen_version} url={url or '-'}"
            )

            self._response_cache[cache_key] = (time.time(), dict(payload))
            response = web.Response(
                text=json.dumps(payload, separators=(",", ":")),
                content_type="application/json",
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.bind(tag=LOG).error(f"OTA POST处理异常: {exc}")
            response = web.Response(
                text=json.dumps({"success": False, "message": "request error."},
                                separators=(",", ":")),
                content_type="application/json",
            )
        finally:
            # 取消时 response 仍为 None：跳过 CORS，让 CancelledError 原样传播。
            # 绝不在 finally 里 return —— 那会吞掉取消信号。
            if response is not None:
                self._add_cors_headers(response)
        return response

    async def handle_get(self, request: web.Request) -> web.Response:
        # 同 handle_post：response 预置 + finally 不 return，防取消时未赋值/吞信号。
        response: Optional[web.Response] = None
        try:
            server = self.config.get("server", {})
            local_ip = get_local_ip()
            ws_port = int(server.get("port", 8000))
            payload = {
                "name": "复果AI",
                "websocket": self._websocket_address(local_ip, ws_port),
                "ota": f"{_firmware_download_base(self.config)}/fuguoai/ota/",
            }
            response = web.Response(
                text=json.dumps(payload, ensure_ascii=False),
                content_type="application/json",
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.bind(tag=LOG).error(f"OTA GET请求异常: {exc}")
            response = web.Response(text="OTA接口异常", content_type="text/plain")
        finally:
            if response is not None:
                self._add_cors_headers(response)
        return response

    async def handle_download(self, request: web.Request) -> web.StreamResponse:
        # 统一防御：虽 return 已在 finally 外，但取消时 finally 仍会访问 response。
        response: Optional[web.StreamResponse] = None
        try:
            rel = request.match_info.get("filename", "")
            if not rel:
                raise web.HTTPBadRequest(text="filename required")
            # 支持 "tenant/xxx.bin"（租户固件）与 "xxx.bin"（根目录通用包）两种；
            # 逐段校验 + realpath 前缀校验，杜绝 ../ 穿越出 data/bin。
            parts = rel.split("/")
            if len(parts) > 2:
                raise web.HTTPBadRequest(text="invalid path")
            tenant = ""
            fname = parts[-1]
            if len(parts) == 2:
                tenant = _tenant_dir(parts[0])
                if not tenant or tenant != parts[0]:
                    raise web.HTTPBadRequest(text="invalid tenant")
            if not re.match(r"^[A-Za-z0-9.\-_]+\.bin$", fname):
                raise web.HTTPBadRequest(text="invalid filename")

            subdir = os.path.join(self.bin_dir, tenant) if tenant else self.bin_dir
            target = os.path.realpath(os.path.join(subdir, fname))
            root = os.path.realpath(self.bin_dir)
            if target != root and not target.startswith(root + os.sep):
                raise web.HTTPForbidden(text="forbidden")
            if not os.path.isfile(target):
                raise web.HTTPNotFound(text="file not found")
            self.logger.bind(tag=LOG).info(
                f"[ota-download] file={rel} remote={request.remote} "
                f"size={os.path.getsize(target)}"
            )
            response: web.StreamResponse = web.FileResponse(path=target)
        except web.HTTPError as err:
            response = err
        except Exception as exc:  # noqa: BLE001
            self.logger.bind(tag=LOG).error(f"固件下载异常: {exc}")
            response = web.Response(text="download error", status=500)
        finally:
            if response is not None:
                try:
                    self._add_cors_headers(response)
                except Exception:  # noqa: BLE001
                    pass
        return response

    @staticmethod
    def _server_time(server: dict) -> dict:
        return {
            "timestamp": int(round(time.time() * 1000)),
            "timezone_offset": int(server.get("timezone_offset", 8)) * 60,
        }
