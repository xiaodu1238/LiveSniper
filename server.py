"""本地 Web 控制台：REST API + 单页前端。

默认只监听 127.0.0.1，避免局域网内被随意访问。
如需外网/局域网访问，在 config.json 里设置 web_host 与 web_token。
"""
import json
import os
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import douyin
import recorder
from notify import CHANNEL_META, Notifier

def _web_dir() -> str:
    """默认使用打包进程序里的界面，保证「界面」与「内核」版本一致。

    只有用户在 config.json 里显式写了 web_dir，才加载外部目录 ——
    否则「exe 放在源码目录里」会导致加载到新版界面配旧版内核，很难排查。"""
    try:
        custom = (config.load().get("web_dir") or "").strip()
    except Exception:
        custom = ""
    if custom and os.path.exists(os.path.join(custom, "index.html")):
        return custom
    return os.path.join(config.RESOURCE_DIR, "web")


WEB_DIR = _web_dir()
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class Api:
    def __init__(self, cfg: dict, monitor, log):
        self.cfg = cfg
        self.monitor = monitor
        self.log = log
        self.lock = threading.Lock()

    # ------------------------------------------------------------ 房间
    def add_room(self, payload: dict):
        raw = (payload.get("input") or "").strip()
        if not raw:
            return False, "请填写直播间地址或房间号"
        try:
            ana = douyin.analyze_input(raw, self.cfg)
        except Exception as e:
            return False, str(e)
        if ana.get("error"):
            return False, ana["error"]

        kind, rid, url = ana["kind"], ana["rid"], ana["url"]
        with self.lock:
            for r in self.cfg["rooms"]:
                if r.get("web_rid") == rid or r.get("url") == url:
                    return False, "该直播间已经在列表里了"

        name = (payload.get("name") or "").strip()
        info = None
        try:
            info = douyin.fetch_room(rid, self.cfg, kind)
            if not name and info.get("author"):
                name = info["author"]
        except Exception as e:
            self.log("新增房间时探测失败：%s" % e, "warn")

        days = payload.get("days") or []
        windows = payload.get("windows") or []
        if isinstance(windows, str):
            windows = _parse_windows(windows)

        room = config.new_room(rid, name or ana.get("nickname") or rid, url,
                               payload.get("quality") or "",
                               days, windows, payload.get("note") or "")
        # 先用「主页链接反查到的身份」预绑定；随后若能探测到房间，再用房间里的身份校正
        room["sec_uid"] = ana.get("sec_uid") or ""
        room["owner_id"] = str(ana.get("owner_id") or "")
        room["nickname"] = ana.get("nickname") or ""
        if info:
            room["last_author"] = info.get("author") or ""
            room["last_title"] = info.get("title") or ""
            room["sec_uid"] = info.get("sec_uid") or room["sec_uid"]
            room["owner_id"] = str(info.get("owner_id") or room["owner_id"])
            room["nickname"] = info.get("author") or room["nickname"]
        with self.lock:
            self.cfg["rooms"].append(room)
            config.save(self.cfg)
        self.log("新增直播间：%s（%s）" % (room["name"], rid))
        return True, "已添加：%s" % room["name"], {"warning": ana.get("warning", "")}

    def relink_room(self, payload: dict):
        """房间号失效时，用新链接重新绑定，其余设置全部保留。"""
        room = self._room(payload.get("id"))
        if not room:
            return False, "房间不存在"
        raw = (payload.get("input") or "").strip()
        if not raw:
            return False, "请粘贴新的直播间地址"
        try:
            ana = douyin.analyze_input(raw, self.cfg)
        except Exception as e:
            return False, str(e)
        if ana.get("error"):
            return False, ana["error"]

        old_sec = (room.get("sec_uid") or "").strip()
        rid, url = ana["rid"], ana["url"]
        try:
            info = douyin.fetch_room(rid, self.cfg, ana["kind"])
        except Exception as e:
            return False, "新地址探测失败：%s" % e

        new_sec = (info.get("sec_uid") or ana.get("sec_uid") or "").strip()
        if old_sec and new_sec and old_sec != new_sec:
            return False, ("这个地址指向的是「%s」，不是原来绑定的「%s」。"
                           "为避免录错人，没有替换。若确认要改成这个主播，"
                           "请先移除再重新添加。"
                           % (info.get("author") or "未知", room.get("nickname") or "原主播"))

        if any(r.get("id") != room["id"] and r.get("web_rid") == rid
               for r in self.cfg.get("rooms", [])):
            return False, "该直播间已经在列表里了"

        room["web_rid"] = rid
        room["url"] = url
        room["sec_uid"] = new_sec or old_sec
        room["owner_id"] = str(info.get("owner_id") or ana.get("owner_id")
                               or room.get("owner_id") or "")
        room["nickname"] = (info.get("author") or ana.get("nickname")
                            or room.get("nickname") or "")
        if info.get("author"):
            room["last_author"] = info["author"]
        with self.lock:
            config.save(self.cfg)
        self.log("已重新绑定直播间：%s → %s" % (room.get("name"), rid))
        return True, "已更新链接：%s" % (info.get("author") or rid)

    def update_room(self, payload: dict):
        room = self._room(payload.get("id"))
        if not room:
            return False, "房间不存在"
        for key in ("name", "quality", "note"):
            if key in payload:
                room[key] = payload[key]
        if "enabled" in payload:
            room["enabled"] = bool(payload["enabled"])
        if "days" in payload:
            room.setdefault("schedule", {})["days"] = payload["days"] or []
        if "windows" in payload:
            w = payload["windows"]
            room.setdefault("schedule", {})["windows"] = \
                _parse_windows(w) if isinstance(w, str) else (w or [])
        config.save(self.cfg)
        return True, "已保存"

    def delete_room(self, payload: dict):
        rid = payload.get("id")
        room = self._room(rid)
        if not room:
            return False, "房间不存在"
        with self.lock:
            self.cfg["rooms"] = [r for r in self.cfg["rooms"] if r["id"] != rid]
            config.save(self.cfg)
        self.log("已移除直播间：%s" % room.get("name"))
        return True, "已移除"

    def _room(self, rid):
        for r in self.cfg.get("rooms", []):
            if r["id"] == rid:
                return r
        return None

    # ------------------------------------------------------------ 配置
    def update_config(self, payload: dict):
        editable = ("record_dir", "ffmpeg", "interval", "jitter", "quality",
                    "segment_seconds", "max_concurrent", "keep_parts",
                    "stall_timeout", "max_retries", "min_free_gb", "proxy")
        for k in editable:
            if k in payload and payload[k] not in ("", None):
                try:
                    if k in ("interval", "segment_seconds", "max_concurrent",
                             "stall_timeout", "max_retries"):
                        self.cfg[k] = int(payload[k])
                    elif k in ("jitter", "min_free_gb"):
                        self.cfg[k] = float(payload[k])
                    elif k == "keep_parts":
                        self.cfg[k] = bool(payload[k])
                    else:
                        self.cfg[k] = str(payload[k])
                except (TypeError, ValueError):
                    return False, "%s 的值不合法" % k
        if "notify" in payload:
            n = payload["notify"] or {}
            cur = self.cfg.setdefault("notify", {})
            if "enabled" in n:
                cur["enabled"] = bool(n["enabled"])
            if "events" in n:
                cur["events"] = n["events"] or []
            if "channels" in n:
                cur["channels"] = n["channels"] or []
            self.monitor.notifier.cfg = self.cfg
        config.save(self.cfg)
        self.log("配置已更新")
        return True, "配置已保存"

    def test_notify(self, payload: dict):
        ch = payload.get("channel") or {}
        if not ch:
            return False, "缺少通道配置"
        ok, msg = self.monitor.notifier.test(ch)
        return ok, msg

    # ------------------------------------------------------------ 抖音登录态
    def login_status(self):
        ck = self.cfg.get("douyin_cookies") or ""
        ok = ("sessionid=" in ck) or ("sid_tt=" in ck)
        return {"ok": True, "logged_in": ok}

    def open_login_page(self):
        """在用户默认浏览器打开抖音登录页（用户自己登录，不弹陌生窗口）。"""
        try:
            webbrowser.open("https://www.douyin.com/")
            return True, ("已在你默认浏览器打开抖音。请扫码登录，"
                          "登录完成后回到本页点「同步登录态」。")
        except Exception as e:
            return False, "打开浏览器失败：%s" % e

    def sync_browser_login(self):
        """读取本机浏览器（Edge 优先）里已登录的抖音 cookie 并保存。

        注意：浏览器运行时 Cookies 文件被独占锁定，读不到 —— 此时返回明确提示。
        """
        try:
            import cdp_browser
        except Exception as e:
            return False, "浏览器模块不可用：%s" % e
        try:
            ck = cdp_browser.read_browser_cookies()
        except Exception as e:
            return False, "读取登录态失败：%s" % e
        if not ck:
            return False, cdp_browser.last_cookie_error() or "没读到抖音 cookie。"
        if ("sessionid=" not in ck) and ("sid_tt=" not in ck):
            return False, ("读到的 cookie 里没有登录凭据（sessionid），说明浏览器还没登录抖音。"
                           "请点「打开抖音登录」→ 扫码登录 → 完全关闭浏览器 → 再点「同步登录态」。")
        self.cfg["douyin_cookies"] = ck
        config.save(self.cfg)
        self.log("已同步本机浏览器的抖音登录态")
        return True, "已同步抖音登录态 ✓ 现在可以直接添加直播间探测/录制了"

    def capture_login(self):
        """弹出一个可见浏览器让用户扫码登录（登录态自动抓取保存）。"""
        try:
            import cdp_browser
        except Exception as e:
            return False, "浏览器模块不可用：%s" % e
        try:
            ck = cdp_browser.capture_login_cookies(timeout=240)
        except Exception as e:
            return False, "登录流程出错：%s" % e
        if not ck:
            return False, ("没等到登录成功。请在弹出的浏览器里用抖音 App 扫码登录，"
                           "登录成功后软件会自动保存。")
        self.cfg["douyin_cookies"] = ck
        config.save(self.cfg)
        self.log("已通过弹窗登录保存抖音登录态")
        return True, "登录成功 ✓ 登录态已保存，现在可以探测/录制了"

    # ------------------------------------------------------------ 其它
    def open_folder(self, payload: dict):
        path = payload.get("path") or ""
        if not path or not os.path.exists(path):
            return False, "文件不存在"
        try:
            if os.name == "nt":
                subprocess.Popen(['explorer', '/select,', os.path.normpath(path)],
                                 creationflags=CREATE_NO_WINDOW)
            elif sys_platform() == "darwin":
                subprocess.Popen(["open", "-R", path])
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(path)])
            return True, "已打开"
        except Exception as e:
            return False, str(e)

    def logs(self, n=200):
        return self.log.tail(n)

    def state(self):
        snap = self.monitor.snapshot()
        snap["config"] = {
            "interval": self.cfg.get("interval"),
            "quality": self.cfg.get("quality"),
            "record_dir": self.cfg.get("record_dir"),
            "max_concurrent": self.cfg.get("max_concurrent"),
            "segment_seconds": self.cfg.get("segment_seconds"),
            "keep_parts": self.cfg.get("keep_parts"),
            "stall_timeout": self.cfg.get("stall_timeout"),
            "max_retries": self.cfg.get("max_retries"),
            "min_free_gb": self.cfg.get("min_free_gb"),
            "notify": self.cfg.get("notify"),
        }
        snap["channel_meta"] = CHANNEL_META
        snap["version"] = config.VERSION
        snap["quality_options"] = config.QUALITY_LABEL
        return snap


def sys_platform():
    import sys
    return sys.platform


def _parse_windows(text):
    """把 '20:00-23:00, 12:30-13:30' 解析成 [['20:00','23:00'], ...]"""
    out = []
    if not text:
        return out
    for part in str(text).replace("，", ",").split(","):
        part = part.strip().replace("~", "-").replace("—", "-")
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.append([a.strip(), b.strip()])
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "LiveSentinel"
    api = None
    token = ""

    def log_message(self, fmt, *args):
        pass  # 静音默认访问日志

    # ------------------------------------------------------------ 工具
    def _ok(self, data):
        self._send(200, "application/json; charset=utf-8",
                   json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _err(self, msg, code=400):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps({"ok": False, "msg": msg}, ensure_ascii=False)
                   .encode("utf-8"))

    def _send(self, code, ctype, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            raw = self.rfile.read(n)
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _authorized(self, query):
        if not self.token:
            return True
        if query.get("token", [""])[0] == self.token:
            return True
        return self.headers.get("X-Token") == self.token

    # ------------------------------------------------------------ 路由
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/favicon.ico":
            self._send(204, "image/x-icon", b"")
            return
        if not self._authorized(query):
            self._err("需要访问令牌", 403)
            return

        if path in ("/", "/index.html"):
            self._serve_index()
            return
        if path == "/api/state":
            self._ok(self.api.state())
            return
        if path == "/api/logs":
            n = int((query.get("n") or ["200"])[0])
            self._ok({"logs": self.api.logs(n)})
            return
        if path == "/api/records":
            self._ok({"records": self.api.monitor.records[::-1]})
            return
        if path == "/api/login/status":
            self._ok(self.api.login_status())
            return
        self._err("未找到", 404)

    def _serve_index(self):
        fp = os.path.join(WEB_DIR, "index.html")
        if not os.path.exists(fp):
            self._err("缺少 web/index.html", 500)
            return
        with open(fp, "rb") as f:
            self._send(200, "text/html; charset=utf-8", f.read())

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if not self._authorized(query):
            self._err("需要访问令牌", 403)
            return
        payload = self._body()
        api = self.api
        extra = None

        try:
            if path == "/api/rooms":
                r = api.add_room(payload)
            elif path == "/api/rooms/relink":
                r = api.relink_room(payload)
            elif path == "/api/rooms/update":
                r = api.update_room(payload)
            elif path == "/api/rooms/delete":
                r = api.delete_room(payload)
            elif path == "/api/rooms/check":
                r = api.monitor.force_check(payload.get("id"))
            elif path == "/api/rooms/record":
                act = payload.get("action")
                if act == "start":
                    r = api.monitor.manual_start(payload.get("id"))
                else:
                    r = api.monitor.manual_stop(payload.get("id"))
            elif path == "/api/monitor":
                act = payload.get("action")
                if act == "start":
                    api.monitor.start()
                    r = (True, "监控已启动")
                elif act == "stop":
                    api.monitor.stop()
                    r = (True, "监控已停止")
                elif act == "pause":
                    api.monitor.paused = True
                    r = (True, "已暂停轮询")
                elif act == "resume":
                    api.monitor.paused = False
                    # 恢复时错峰：暂停期间各房间 next_check 全部过期，
                    # 若不处理会在同一 tick 内 3 房间齐射，触发平台风控
                    import random as _rand
                    _iv = int(api.cfg.get("interval") or 60)
                    _now = time.time()
                    for _i, _room in enumerate(api.cfg.get("rooms", [])):
                        _st = api.monitor.state.get(_room["id"])
                        if _st and not _st.get("session"):
                            _st["next_check"] = (_now
                                                 + _i * max(_iv // 2, 15)
                                                 + _rand.uniform(5, 20))
                            _st["status_text"] = "错峰等待"
                    r = (True, "已恢复轮询（房间错峰调度）")
                elif act == "checkall":
                    for _i, room in enumerate(api.cfg.get("rooms", [])):
                        if _i:
                            time.sleep(2)  # 错峰，避免同时探测触发风控
                        api.monitor.force_check(room["id"])
                    r = (True, "已触发全部探测（错峰）")
                else:
                    r = (False, "未知操作")
            elif path == "/api/config":
                r = api.update_config(payload)
            elif path == "/api/notify/test":
                r = api.test_notify(payload)
            elif path == "/api/open":
                r = api.open_folder(payload)
            elif path == "/api/login/open":
                r = api.open_login_page()
            elif path == "/api/login/sync":
                r = api.sync_browser_login()
            elif path == "/api/login/capture":
                r = api.capture_login()
            elif path == "/api/quit":
                # exe 模式没有控制台窗口，必须由界面提供退出入口
                self._ok({"ok": True, "msg": "程序已退出"})
                api.log("用户从控制台退出程序")

                def _bye():
                    time.sleep(0.6)
                    try:
                        api.monitor.stop()
                    except Exception:
                        pass
                    os._exit(0)

                threading.Thread(target=_bye, daemon=True).start()
                return
            else:
                r = (False, "未知接口")
            ok, msg = r[0], r[1]
            if len(r) > 2:
                extra = r[2]
        except Exception as e:
            ok, msg = False, "服务器异常：%s" % e
        self._ok({"ok": ok, "msg": msg, "extra": extra})


class ConsoleServer:
    def __init__(self, cfg: dict, monitor, log, host=None, port=8765):
        self.cfg = cfg
        self.log = log
        self.api = Api(cfg, monitor, log)
        self.host = host or cfg.get("web_host") or "127.0.0.1"
        self.port = int(cfg.get("web_port") or port)
        self.token = "" if self.host in ("127.0.0.1", "localhost") \
            else (cfg.get("web_token") or "")
        self.httpd = None

    def start(self):
        handler = type("BoundHandler", (Handler,), {"api": self.api,
                                                    "token": self.token})
        for candidate in range(self.port, self.port + 20):
            try:
                self.httpd = ThreadingHTTPServer((self.host, candidate), handler)
                self.port = candidate
                break
            except OSError:
                continue
        if not self.httpd:
            raise RuntimeError("端口被占用，无法启动控制台")
        threading.Thread(target=self.httpd.serve_forever, daemon=True,
                         name="console").start()
        url = "http://%s:%d/" % ("127.0.0.1" if self.host == "0.0.0.0" else self.host,
                                 self.port)
        if self.token:
            url += "?token=%s" % self.token
        return url

    def open_browser(self, url):
        """返回是否成功唤起浏览器。"""
        try:
            return bool(webbrowser.open(url))
        except Exception:
            return False
