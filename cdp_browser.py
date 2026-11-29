"""用标准库驱动本机真实 Chrome / Edge 取页面（绕过抖音无头检测）。

抖音会区分「脚本/无头浏览器」和「真人浏览器」。直接 HTTP 请求、甚至
无头 Chrome 都会被甩验证码页。但本机那个你正登录着抖音的浏览器窗口
能正常看——本模块就用 CDP(Chrome DevTools Protocol) 协议，以「同一份
浏览器 exe + 复制出来的登录态 profile」启动一个真实(非无头)浏览器实例，
导航到直播间，再把渲染后的 DOM 读回来。抖音看到的是真浏览器，风控放行。

纯标准库实现：自带一个最小 RFC6455 WebSocket 客户端（无需第三方包）。

浏览器选择：优先使用系统自带的 Edge（微软浏览器）；若 Edge 不可用或启动
失败，再回退到 Chrome。两者都打不开时才返回空。登录弹窗为可见窗口，
用户可直接扫码/手机号登录。
"""
import os
import sys
import json
import time
import struct
import base64
import socket
import hashlib
import subprocess
import tempfile
import shutil
import threading

_HANDSHAKE_KEY = base64.b64encode(os.urandom(16)).decode()


# ---------------------------------------------------------------- WebSocket
class _WS:
    """极简 WebSocket 客户端（仅发文本、收文本，自动回 pong）。"""

    def __init__(self, url: str, timeout: float = 30):
        import urllib.parse as up
        p = up.urlparse(url)
        self.host = p.hostname
        self.port = p.port or (443 if p.scheme == "wss" else 80)
        self.path = p.path or "/"
        if p.query:
            self.path += "?" + p.query
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._send_handshake()
        self._buf = b""
        self._msg = []
        self._lock = threading.Lock()

    def _send_handshake(self):
        req = (
            "GET %s HTTP/1.1\r\nHost: %s:%d\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ) % (self.path, self.host, self.port, _HANDSHAKE_KEY)
        self.sock.sendall(req.encode("ascii"))
        # 读响应头直到 \r\n\r\n
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WS handshake failed")
            resp += chunk
        if b" 101 " not in resp.split(b"\r\n", 1)[0]:
            raise RuntimeError("WS handshake not 101: " + resp[:80].decode("utf-8", "ignore"))

    @staticmethod
    def _mask(payload: bytes) -> bytes:
        key = os.urandom(4)
        masked = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        return key + masked

    def send(self, text: str):
        payload = text.encode("utf-8")
        frame = bytearray()
        frame.append(0x81)  # FIN + text
        ln = len(payload)
        if ln < 126:
            frame.append(0x80 | ln)
        elif ln < 65536:
            frame.append(0x80 | 126)
            frame += struct.pack(">H", ln)
        else:
            frame.append(0x80 | 127)
            frame += struct.pack(">Q", ln)
        frame += self._mask(payload)
        self.sock.sendall(bytes(frame))

    def _recv_frame(self):
        hdr = self._recv_exact(2)
        fin = (hdr[0] & 0x80) != 0
        opcode = hdr[0] & 0x0F
        masked = (hdr[1] & 0x80) != 0
        ln = hdr[1] & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", self._recv_exact(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", self._recv_exact(8))[0]
        if masked:
            self._recv_exact(4)  # 服务端一般不强校验，跳过 mask key
        data = self._recv_exact(ln)
        return fin, opcode, data

    def _recv_exact(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise RuntimeError("WS recv closed")
            out += chunk
        return out

    def recv(self) -> str:
        """阻塞收一条文本消息（处理 ping/pong/分片）。"""
        while True:
            fin, opcode, data = self._recv_frame()
            if opcode == 0x9:  # ping -> 回 pong
                self._send_pong(data)
                continue
            if opcode == 0x8:  # close
                raise RuntimeError("WS closed by peer")
            if opcode == 0x1 or opcode == 0x0:  # text / continuation
                self._msg.append(data)
                if fin:
                    msg = b"".join(self._msg)
                    self._msg = []
                    return msg.decode("utf-8", "ignore")

    def _send_pong(self, data: bytes):
        frame = bytearray()
        frame.append(0x8A)
        ln = len(data)
        frame.append(ln)
        frame += data
        try:
            self.sock.sendall(bytes(frame))
        except Exception:
            pass

    def close(self):
        try:
            self.sock.sendall(b"\x88\x00")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 浏览器选择
_UA_CACHE: dict = {}


def _exe_file_version(exe: str) -> str:
    """直接读 exe 的版本资源，**绝不启动进程**。

    Windows 上 `msedge.exe --version` 不会输出版本，反而会正常拉起一个
    带界面的浏览器窗口（历史遗留的大坑），所以这里用 WinAPI 读版本号。
    """
    try:
        import ctypes
        import struct
        size = ctypes.windll.version.GetFileVersionInfoSizeW(exe, None)
        if not size:
            return ""
        data = ctypes.create_string_buffer(size)
        if not ctypes.windll.version.GetFileVersionInfoW(exe, 0, size, data):
            return ""
        val = ctypes.c_void_p()
        blen = ctypes.c_uint()
        if not ctypes.windll.version.VerQueryValueW(
                data, "\\", ctypes.byref(val), ctypes.byref(blen)):
            return ""
        ffi = ctypes.string_at(val.value, 16)
        _sig, _struc, ms, ls = struct.unpack("<IIII", ffi[:16])
        return "%d.%d.%d.%d" % (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except Exception:
        return ""


def _real_chrome_ua(exe: str = "") -> str:
    """取本机浏览器的真实版本号拼 UA，避免被认成旧浏览器。"""
    ver = "124.0.0.0"
    if exe:
        cached = _UA_CACHE.get(exe)
        if cached is None:
            cached = _exe_file_version(exe) or "124.0.0.0"
            _UA_CACHE[exe] = cached
        ver = cached
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/%s Safari/537.36" % ver)
    # 若实际是 Edge，把 UA 里的 Chrome 标记换成 Edge，避免指纹对不上
    if exe and "edge" in exe.lower():
        ua = ua.replace("Chrome/%s" % ver, "Edge/%s" % ver)
    return ua


def _browser_exes():
    """Edge 优先的本机浏览器 exe 列表（仅返回真实存在的，去重）。"""
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    cands = [
        os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(local, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(pf86, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local, r"Google\Chrome\Application\chrome.exe"),
    ]
    seen, out = set(), []
    for e in cands:
        if e not in seen and os.path.isfile(e):
            seen.add(e)
            out.append(e)
    return out


def _candidate_browsers():
    """返回 [(exe, profile_dir), ...]，Edge 优先，其次 Chrome。

    每个浏览器都配对它「自己」的 user-data profile 目录（app-bound 加密要求
    必须用同一个浏览器的 exe 打开对应 profile，否则 cookie 解不开）。
    """
    local = os.environ.get("LOCALAPPDATA", "")
    out = []

    def _collect(exe, data_base):
        if not exe or not os.path.isdir(data_base):
            return
        for name in ["Default"] + sorted(
                x for x in os.listdir(data_base) if x.startswith("Profile")):
            d = os.path.join(data_base, name)
            if os.path.isdir(d):
                out.append((exe, d))

    exes = _browser_exes()
    edge_exe = next((e for e in exes if "edge" in e.lower()), "")
    _collect(edge_exe, os.path.join(local, "Microsoft", "Edge", "User Data"))
    chrome_exe = next((e for e in exes if "chrome" in e.lower()), "")
    _collect(chrome_exe, os.path.join(local, "Google", "Chrome", "User Data"))
    return out


_PROFILE_CACHE = {}

# 复制 profile 时跳过的大目录（纯缓存，与登录态无关）
_SKIP_DIRS = ("Cache", "Code Cache", "GPUCache", "Media Cache",
              "Service Worker", "ShaderCache", "optimization_guide",
              "pnacl", "SwiftShader", "GrShaderCache", "DawnCache",
              "GraphiteDawnCache", "component_crx_cache",
              "Crashpad", "BrowserMetrics", "GrShaderCache")


def _copy_profile(src: str) -> str:
    """把某个浏览器 profile（形如 `.../User Data/Default`）复制成一个可用的
    `--user-data-dir` 目录，返回该目录；失败返回空串。同一 src 只复制一次并缓存。

    ⚠️ 结构必须是 `<tmp>/<profile名>/...`，并把**上级目录的 `Local State`** 一并带上。
    否则 Chromium 会把 `<tmp>` 当成一个全新的 user-data-dir 并新建空 profile，
    用户真实的 cookie / 登录态全部丢失（这正是过去「复制 profile 也没登录态」的隐藏原因）。
    """
    if src in _PROFILE_CACHE and os.path.isdir(_PROFILE_CACHE[src]):
        return _PROFILE_CACHE[src]
    dst = tempfile.mkdtemp(prefix="ls_ud_")
    try:
        # 上级的 Local State（里面存着 cookie 加密主密钥），必须带
        parent = os.path.dirname(src)
        ls = os.path.join(parent, "Local State")
        if os.path.isfile(ls):
            try:
                shutil.copy2(ls, os.path.join(dst, "Local State"))
            except Exception:
                pass
        # profile 本体放进 <tmp>/<profile名>/
        dflt = os.path.join(dst, os.path.basename(src) or "Default")
        os.makedirs(dflt, exist_ok=True)
        for name in os.listdir(src):
            s = os.path.join(src, name)
            if os.path.isdir(s):
                if name in _SKIP_DIRS:
                    continue
                try:
                    shutil.copytree(s, os.path.join(dflt, name),
                                    dirs_exist_ok=True)
                except Exception:
                    pass
            else:
                try:
                    shutil.copy2(s, os.path.join(dflt, name))
                except Exception:
                    pass
        _PROFILE_CACHE[src] = dst
        return dst
    except Exception:
        return ""


def _light_profile_copy(src: str) -> str:
    """只复制「读 cookie」所必需的最小文件，速度远快于整份 profile。

    需要：`<tmp>/Local State` + `<tmp>/<profile名>/Network/Cookies`（+ Preferences）。
    同样保持正确的目录层级，否则浏览器读不到 Cookie 库。
    """
    dst = tempfile.mkdtemp(prefix="ls_ck_")
    try:
        parent = os.path.dirname(src)
        ls = os.path.join(parent, "Local State")
        if os.path.isfile(ls):
            try:
                shutil.copy2(ls, os.path.join(dst, "Local State"))
            except Exception:
                pass
        dflt = os.path.join(dst, os.path.basename(src) or "Default")
        os.makedirs(os.path.join(dflt, "Network"), exist_ok=True)
        for rel in (os.path.join("Network", "Cookies"), "Preferences"):
            s = os.path.join(src, rel)
            if os.path.isfile(s):
                try:
                    shutil.copy2(s, os.path.join(dflt, rel))
                except Exception:
                    pass
        return dst
    except Exception:
        return ""


def _login_profile_dir() -> str:
    """登录专用持久化 profile 目录：登录一次后保留，后续探测/录制复用。
    这样浏览器本身带着登录态（不单靠 cookie 字符串传递），成功率更高。"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "LiveSentinel", "browser_profile")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _try_launch(exe: str, profile: str, port: int, visible: bool,
                fresh: bool = False, tmp_dir: str = ""):
    """用 exe 启动一个带 CDP 调试端口的真实浏览器。

    成功（调试端口起来）返回 proc，否则 kill 并返回 None。

    优先级：tmp_dir（现成目录）> fresh（登录专用持久 profile）> 复制 profile。
    """
    if tmp_dir:
        tmp = tmp_dir
    elif fresh:
        tmp = _login_profile_dir()
    else:
        tmp = _copy_profile(profile)
    if not tmp:
        return None
    args = [
        exe,
        "--remote-debugging-port=%d" % port,
        "--no-first-run",
        "--no-default-browser-check",
        "--no-proxy-server",           # 直连，避开本机代理软件故障
        "--disable-blink-features=AutomationControlled",
        "--user-agent=" + _real_chrome_ua(exe),
        "--user-data-dir=" + tmp,
    ]
    if visible:
        # 登录场景：弹一个看得见的窗口，用户直接扫码
        args += ["--window-position=150,120", "--window-size=1100,820"]
    else:
        # 无头模式：完全不出现窗口/任务栏闪烁。
        # UA 已在上面用真实 UA 覆盖，避免 HeadlessChrome 指纹被识别。
        args += ["--headless=new", "--window-size=1280,900"]
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return None
    for _ in range(60):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return proc
        except Exception:
            if proc.poll() is not None:
                return None
            time.sleep(0.3)
    try:
        proc.kill()
    except Exception:
        pass
    return None


_cdp_state = {"proc": None, "port": 0, "base": "", "profile_dir": ""}


def _ensure_browser(uport: int = 9361) -> str:
    """启动(或复用)一个用于渲染的非无头浏览器，返回 DevTools 基础地址。

    优先复用「登录专用持久 profile」（登录过抖音后自带登录态，且免去每次
    启动都复制用户 profile 的开销——复制慢且浏览器运行中常失败，是探测
    间歇性拿到无登录空壳页的根因）。若该 profile 被登录窗口占用，再退回
    复制用户本机 profile 的旧方案。
    """
    if _cdp_state["proc"] and _cdp_state["proc"].poll() is None:
        return _cdp_state["base"]
    # 1) 持久登录 profile（首选）
    try:
        cands = _candidate_browsers()
        if cands:
            proc = _try_launch(cands[0][0], "", uport, visible=False, fresh=True)
            if proc:
                base = "http://127.0.0.1:%d" % uport
                _cdp_state.update(proc=proc, port=uport, base=base,
                                  profile_dir=_login_profile_dir())
                return base
    except Exception:
        pass
    # 2) 复制用户本机 profile（兜底）
    for exe, prof in _candidate_browsers():
        proc = _try_launch(exe, prof, uport, visible=False)
        if proc:
            base = "http://127.0.0.1:%d" % uport
            _cdp_state.update(proc=proc, port=uport, base=base, profile_dir=prof)
            return base
    return ""


def fetch_html(url: str, timeout: int = 35, cookie_str: str = "") -> str:
    """用本机真实浏览器渲染 url，返回完整 outerHTML；失败返回空串。

    cookie_str：登录态 cookie（"k=v; k2=v2"），若提供则注入后再访问，
    可绕过抖音对游客的验证码风控。
    """
    base = _ensure_browser()
    if not base:
        return ""
    import urllib.request
    try:
        ver = json.loads(urllib.request.urlopen(base + "/json/version", timeout=10)
                         .read().decode("utf-8", "ignore"))
        bws = ver.get("webSocketDebuggerUrl")
        if not bws:
            return ""
    except Exception:
        return ""
    try:
        sock = _WS(bws, timeout=timeout)
    except Exception:
        return ""

    msg_id = 0

    def _cmd(method, params=None, session=None):
        nonlocal msg_id
        msg_id += 1
        payload = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        if session:
            payload["sessionId"] = session
        sock.send(json.dumps(payload))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                line = sock.recv()
            except Exception:
                return None
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("id") == msg_id:
                return obj
        return None

    try:
        created = _cmd("Target.createTarget", {"url": "about:blank"})
        target_id = (created or {}).get("result", {}).get("targetId")
        if not target_id:
            return ""
        attached = _cmd("Target.attachToTarget",
                        {"targetId": target_id, "flatten": True})
        session = (attached or {}).get("result", {}).get("sessionId")
        if not session:
            return ""
        _cmd("Page.enable", session=session)
        _cmd("Runtime.enable", session=session)
        # 注入登录态 cookie
        if cookie_str:
            for ck in _cookie_list(cookie_str):
                _cmd("Network.setCookie", ck, session=session)
        _cmd("Page.navigate", {"url": url}, session=session)
        html = ""
        for _ in range(int(timeout)):
            time.sleep(1)
            r = _cmd("Runtime.evaluate",
                     {"expression": "document.readyState", "returnByValue": True},
                     session=session)
            rs = (r or {}).get("result", {}).get("result", {}).get("value") \
                if r else None
            if rs == "complete":
                time.sleep(2.5)
                big = _cmd("Runtime.evaluate",
                           {"expression": "document.documentElement.outerHTML",
                            "returnByValue": True}, session=session)
                if big and "result" in big:
                    html = (big["result"].get("result", {}) or {}).get("value", "")
                break
        _cmd("Target.closeTarget", {"targetId": target_id})
        return html or ""
    finally:
        sock.close()


def _cookie_list(cookie_str: str):
    """把 "k=v; k2=v2" 转成 CDP Network.setCookie 需要的 dict 列表。"""
    out = []
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        for dom in (".douyin.com", ".iesdouyin.com", ".bytedance.com"):
            out.append({
                "name": k, "value": v, "domain": dom, "path": "/",
                "secure": True, "httpOnly": True,
            })
    return out


# ---------------------------------------------------------------- 一键登录抓态
def capture_login_cookies(timeout: int = 180) -> str:
    """弹出一个「可见」的真实浏览器到抖音官网，等用户登录，
    登录成功后自动读出 sessionid 等登录态 cookie 并返回字符串。
    超时或被取消返回空串。优先 Edge，Chrome 打不开则回退。
    """
    import urllib.request
    port = 9365
    for exe in _browser_exes():
        # 登录场景：用持久登录 profile 弹出可见窗口，用户扫码即可
        proc = _try_launch(exe, "", port, visible=True, fresh=True)
        if not proc:
            continue  # 这个浏览器起不来，换下一个
        base = "http://127.0.0.1:%d" % port
        _cdp_state.update(proc=proc, port=port, base=base,
                          profile_dir=_login_profile_dir())
        try:
            ver = json.loads(urllib.request.urlopen(base + "/json/version", timeout=10)
                             .read().decode("utf-8", "ignore"))
            bws = ver["webSocketDebuggerUrl"]
            sock = _WS(bws, timeout=timeout)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
            continue

        msg_id = 0

        def _cmd(method, params=None, session=None):
            nonlocal msg_id
            msg_id += 1
            payload = {"id": msg_id, "method": method}
            if params:
                payload["params"] = params
            if session:
                payload["sessionId"] = session
            sock.send(json.dumps(payload))
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    line = sock.recv()
                except Exception:
                    return None
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("id") == msg_id:
                    return obj
            return None

        try:
            cr = _cmd("Target.createTarget", {"url": "https://www.douyin.com/"})
            tid = (cr or {}).get("result", {}).get("targetId")
            if not tid:
                continue
            sid = _cmd("Target.attachToTarget",
                       {"targetId": tid, "flatten": True}).get("result", {}).get("sessionId")
            if not sid:
                continue
            _cmd("Page.enable", session=sid)
            _cmd("Network.enable", session=sid)
            _cmd("Page.navigate", {"url": "https://www.douyin.com/"}, session=sid)
            # 轮询等待「真正的登录态」出现：
            # 关键——passport_csrf_token 游客也有，绝不能当登录凭证！
            # 只有 sessionid / sid_tt 才是真登录，且需连续两次确认（防抖）。
            stable = 0
            for _ in range(int(timeout / 2)):
                time.sleep(2)
                gc = _cmd("Network.getCookies",
                          {"urls": ["https://www.douyin.com/",
                                    "https://live.douyin.com/"]}, session=sid)
                cks = (gc or {}).get("result", {}).get("cookies", [])
                names = {c["name"]: c["value"] for c in cks}
                if names.get("sessionid") or names.get("sid_tt"):
                    stable += 1
                    if stable >= 2:
                        keep = ("sessionid", "sid_tt", "uid_tt",
                                "passport_csrf_token", "passport_auth_status",
                                "odin_tt", "ttwid", "__ac_nonce",
                                "__ac_signature", "web_sign_token",
                                "s_v_web_id", "UIFID_TEMP", "x-web-secsdk-uid",
                                "sid_guard", "store-idc", "store-country-code")
                        parts = ["%s=%s" % (n, names[n]) for n in keep if n in names]
                        for n, v in names.items():
                            if n not in keep:
                                parts.append("%s=%s" % (n, v))
                        return "; ".join(parts)
                else:
                    stable = 0
            continue  # 这个浏览器没登录成功，换下一个试试
        finally:
            sock.close()
            try:
                proc.terminate()
            except Exception:
                pass
    return ""


_LAST_CK_ERROR = ""


def last_cookie_error() -> str:
    """最近一次 read_browser_cookies 失败的原因（供界面提示）。"""
    return _LAST_CK_ERROR


def read_browser_cookies(timeout: int = 45) -> str:
    """读取「本机浏览器（Edge 优先）」里 douyin 的 cookie 串。

    做法：复制用户真实 profile → 启动隐藏实例 → CDP `Network.getCookies` 取回。
    由浏览器自身解密，因此可绕过 Chrome 127+ 的 app-bound 加密限制。

    ⚠️ 浏览器正在运行时，`Network/Cookies` 被独占锁定，无法复制/读取 ——
    此时返回空串，并在 `last_cookie_error()` 里给出可操作的提示。
    """
    global _LAST_CK_ERROR
    _LAST_CK_ERROR = ""
    import urllib.request
    port = 9377

    def _extract(proc, base):
        try:
            ver = json.loads(urllib.request.urlopen(
                base + "/json/version", timeout=10).read().decode("utf-8", "ignore"))
            sock = _WS(ver["webSocketDebuggerUrl"], timeout=timeout)
        except Exception:
            return ""
        msg_id = 0

        def _cmd(method, params=None, session=None):
            nonlocal msg_id
            msg_id += 1
            payload = {"id": msg_id, "method": method}
            if params:
                payload["params"] = params
            if session:
                payload["sessionId"] = session
            sock.send(json.dumps(payload))
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    obj = json.loads(sock.recv())
                except Exception:
                    return None
                if obj.get("id") == msg_id:
                    return obj
            return None

        try:
            cr = _cmd("Target.createTarget", {"url": "https://www.douyin.com/"})
            tid = (cr or {}).get("result", {}).get("targetId")
            if not tid:
                return ""
            sid = (_cmd("Target.attachToTarget",
                        {"targetId": tid, "flatten": True}) or {}) \
                .get("result", {}).get("sessionId")
            if not sid:
                return ""
            _cmd("Network.enable", session=sid)
            _cmd("Page.navigate", {"url": "https://www.douyin.com/"}, session=sid)
            time.sleep(3)
            gc = _cmd("Network.getCookies",
                      {"urls": ["https://www.douyin.com/",
                                "https://live.douyin.com/"]}, session=sid)
            cks = (gc or {}).get("result", {}).get("cookies", [])
            if not cks:
                return ""
            return "; ".join("%s=%s" % (c["name"], c["value"]) for c in cks)
        finally:
            sock.close()

    for exe, prof in _candidate_browsers():
        tmp = _light_profile_copy(prof)
        if not tmp:
            continue
        ckfile = os.path.join(tmp, os.path.basename(prof) or "Default",
                              "Network", "Cookies")
        if not os.path.isfile(ckfile) or os.path.getsize(ckfile) < 100:
            _LAST_CK_ERROR = (
                "浏览器正在运行（cookie 文件被占用），无法读取。\n"
                "请**完全退出浏览器**（关闭所有窗口；Edge 若在托盘/后台也要结束进程）"
                "后，再点「同步登录态」。")
            continue
        proc = _try_launch(exe, prof, port, visible=False, tmp_dir=tmp)
        if not proc:
            continue
        base = "http://127.0.0.1:%d" % port
        try:
            ck = _extract(proc, base)
        finally:
            try:
                proc.terminate()
            except Exception:
                pass
        if ck and ("sessionid=" in ck or "ttwid=" in ck):
            return ck
    if not _LAST_CK_ERROR:
        _LAST_CK_ERROR = "没能从本机浏览器读到抖音 cookie。"
    return ""


def shutdown():
    """关掉我们启动的浏览器实例。"""
    proc = _cdp_state.get("proc")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    _cdp_state["proc"] = None


if __name__ == "__main__":
    try:
        h = fetch_html("https://live.douyin.com/80596524973")
        print("HTML len:", len(h))
        print("captcha?", "验证码中间页" in h)
        print("has __pace_f?", "self.__pace_f" in h)
    finally:
        shutdown()
