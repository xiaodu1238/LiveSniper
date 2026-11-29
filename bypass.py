"""读取本机已登录浏览器（Chrome / Edge）的抖音 cookie，用于绕过抖音风控。

抖音对「非浏览器」请求会返回验证码中间页。本机浏览器里你已登录抖音，
带着这些 cookie 去请求就等于「以你的身份」访问，绝大多数情况下能过风控。

实现要点（仅 Windows）：
  · Local State 里的 os_crypt.encrypted_key 用系统 DPAPI 解密出 AES 主密钥
    （ctypes 调 crypt32.dll 的 CryptUnprotectData，无需第三方包）。
  · Cookie 值以 v10/v11 前缀存储，用 cryptography 做 AES-256-GCM 解密。
  · Chrome 127+ 启用了 app-bound 加密，DPAPI 可能解不出主密钥——此时优雅返回空，
    不影响程序其他能力，只是这路绕过失效。

全部用 try/except 包住：任何一步失败都返回 ""，绝不让调用方崩溃。
"""
import os

# 仅 Windows 可用
import sys
_IS_WIN = sys.platform.startswith("win")

# DPAPI / cryptography 在导入期就可能失败，统一保护
try:
    import ctypes
    import ctypes.wintypes
    _HAS_WIN = _IS_WIN
except Exception:
    _HAS_WIN = False

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _HAS_CRYPTO = True
except Exception:
    _HAS_CRYPTO = False


# ---------------------------------------------------------------- DPAPI
def _dpapi_unprotect(data: bytes) -> bytes:
    """用系统 DPAPI 解密（CryptUnprotectData）。失败抛异常由上层吞掉。"""
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_byte))]

    p_data_in = DATA_BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(
        data, len(data)), ctypes.POINTER(ctypes.c_byte)))
    p_data_out = DATA_BLOB(0, None)
    res = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(p_data_in), None, None, None, None, 0,
        ctypes.byref(p_data_out))
    if not res:
        raise RuntimeError("CryptUnprotectData failed")
    out = ctypes.string_at(p_data_out.pbData, p_data_out.cbData)
    ctypes.windll.kernel32.LocalFree(p_data_out.pbData)
    return out


# ---------------------------------------------------------------- 取主密钥
def _chrome_key(local_state_path: str) -> bytes:
    import json
    import base64
    with open(local_state_path, "r", encoding="utf-8") as f:
        ls = json.load(f)
    b64 = ls["os_crypt"]["encrypted_key"]
    enc = base64.b64decode(b64)
    # 形如 b"DPAPI" + 真正被 DPAPI 保护的密钥
    if enc[:6] != b"DPAPI":
        raise RuntimeError("unexpected key prefix")
    return _dpapi_unprotect(enc[6:])


def _decrypt_value(enc_value: bytes, key: bytes) -> str:
    if not enc_value:
        return ""
    # 老版本：直接 DPAPI 包裹
    if not enc_value.startswith(b"v10") and not enc_value.startswith(b"v11"):
        try:
            return _dpapi_unprotect(enc_value).decode("utf-8", "ignore")
        except Exception:
            return ""
    # v10 / v11：AES-256-GCM
    if not _HAS_CRYPTO:
        return ""
    nonce = enc_value[3:15]
    ct = enc_value[15:]
    try:
        plain = AESGCM(key).decrypt(nonce, ct, None)
        return plain.decode("utf-8", "ignore")
    except Exception:
        # app-bound 加密等情况：解密失败
        return ""


# ---------------------------------------------------------------- 读浏览器
def _browser_cookie_string(profile_dir: str, domains) -> str:
    """从某个浏览器的 Cookies sqlite 里取出匹配域名的 cookie，拼成字符串。"""
    cookie_db = os.path.join(profile_dir, "Network", "Cookies")
    if not os.path.exists(cookie_db):
        cookie_db = os.path.join(profile_dir, "Cookies")
    if not os.path.exists(cookie_db):
        return ""
    key = None
    local_state = os.path.join(os.path.dirname(profile_dir), "Local State")
    if os.path.exists(local_state):
        try:
            key = _chrome_key(local_state)
        except Exception:
            key = None
    if key is None and not _HAS_CRYPTO:
        # 没有密钥也至少尝试老格式（v10 之前），否则无能为力
        pass

    cookies = {}
    try:
        import sqlite3
        # 文件可能被浏览器锁住，先复制出来再读
        import tempfile
        import shutil
        tmp = os.path.join(tempfile.gettempdir(), "ls_cookies_%s.db"
                           % abs(hash(profile_dir)))
        try:
            shutil.copyfile(cookie_db, tmp)
        except Exception:
            tmp = cookie_db
        conn = sqlite3.connect(tmp)
        try:
            cur = conn.execute(
                "SELECT name, value, encrypted_value, host_key FROM cookies")
            for name, value, enc_value, host in cur.fetchall():
                hl = (host or "").lower()
                if not any(d in hl for d in domains):
                    continue
                v = value or ""
                if not v and enc_value:
                    v = _decrypt_value(enc_value, key) if key else ""
                if v:
                    cookies[name] = v
        finally:
            conn.close()
            if tmp != cookie_db and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass
    except Exception:
        return ""
    if not cookies:
        return ""
    return "; ".join("%s=%s" % (k, v) for k, v in cookies.items())


def get_douyin_cookies() -> str:
    """返回拼接好的抖音 Cookie 头字符串；读不到则返回空串。"""
    if not _HAS_WIN:
        return ""
    domains = ("douyin.com", "iesdouyin.com", "bytedance.com")
    candidates = []
    local = os.environ.get("LOCALAPPDATA", "")
    # Chrome
    chrome = os.path.join(local, "Google", "Chrome", "User Data")
    if os.path.isdir(chrome):
        candidates.append(os.path.join(chrome, "Default"))
        # 其他 profile
        try:
            for n in os.listdir(chrome):
                if n.startswith("Profile"):
                    candidates.append(os.path.join(chrome, n))
        except Exception:
            pass
    # Edge
    edge = os.path.join(local, "Microsoft", "Edge", "User Data")
    if os.path.isdir(edge):
        candidates.append(os.path.join(edge, "Default"))
        try:
            for n in os.listdir(edge):
                if n.startswith("Profile"):
                    candidates.append(os.path.join(edge, n))
        except Exception:
            pass

    for c in candidates:
        try:
            s = _browser_cookie_string(c, domains)
            if s:
                return s
        except Exception:
            continue
    return ""


# 简单缓存，避免每次轮询都读一次浏览器数据库
_cache = {"value": None, "ts": 0.0}


def get_cached_douyin_cookies(ttl: float = 300.0):
    import time
    now = time.time()
    if _cache["value"] is not None and now - _cache["ts"] < ttl:
        return _cache["value"]
    v = get_douyin_cookies()
    _cache["value"] = v
    _cache["ts"] = now
    return v


# ---------------------------------------------------------------- 无头浏览器取页
# cookie 直读（DPAPI/AES）在新版 Chrome（127+ app-bound 加密）上会失效。
# 更强的兜底：直接驱动本机真实 Chrome/Edge 的无头模式渲染页面——
# 抖音看到的就是真浏览器（完整 JS 引擎 + 指纹），风控自然放行。
# 不碰用户 profile（用一次性临时目录），浏览器开着也不冲突。

def find_browser_exe() -> str:
    """按优先级找本机的 Chrome / Edge 可执行文件。找不到返回空串。"""
    import os
    cands = []
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    cands += [
        os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(pf86, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(pf86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(local, r"Microsoft\Edge\Application\msedge.exe"),
    ]
    for c in cands:
        try:
            if c and os.path.isfile(c):
                return c
        except Exception:
            continue
    return ""


def _find_user_profiles() -> list:
    """返回本机 Chrome / Edge 的「用户资料目录」(含 Default 与各 Profile N)。"""
    import os
    out = []
    local = os.environ.get("LOCALAPPDATA", "")
    bases = [
        (os.path.join(local, "Google", "Chrome", "User Data"), "chrome"),
        (os.path.join(local, "Microsoft", "Edge", "User Data"), "edge"),
    ]
    for base, kind in bases:
        if not os.path.isdir(base):
            continue
        for name in ("Default",):
            d = os.path.join(base, name)
            if os.path.isdir(d):
                out.append((d, kind))
        try:
            for n in sorted(os.listdir(base)):
                if n.startswith("Profile"):
                    d = os.path.join(base, n)
                    if os.path.isdir(d):
                        out.append((d, kind))
        except Exception:
            pass
    return out


# 复用的临时 profile（带登录态那份），整个会话只复制一次
_login_profile_cache = {"dir": None}


def _get_login_profile() -> str:
    """把本机已登录的浏览器资料复制到临时目录（只做一次），返回该目录。

    用「同一份 chrome.exe」打开复制后的 profile，app-bound 加密能解、
    cookie 完整，等于以你的身份访问，风控放行。返回空串表示复制失败。
    """
    if _login_profile_cache["dir"] and os.path.isdir(_login_profile_cache["dir"]):
        return _login_profile_cache["dir"]
    import os
    import shutil
    import tempfile

    # 需要带走的文件/目录（登录态核心），跳过体积大的缓存
    keep = ("Cookies", "Local State", "Secure Preferences", "Preferences",
            "Network", "Local Storage", "Session Storage", "Databases",
            "IndexedDB", "Web Data", "Login Data")
    skip_dirs = ("Cache", "Code Cache", "GPUCache", "Media Cache",
                 "Service Worker", "ShaderCache", "optimization_guide",
                 "pnacl", "SwiftShader", "GrShaderCache")

    for src, _kind in _find_user_profiles():
        dst = tempfile.mkdtemp(prefix="ls_login_")
        try:
            for name in os.listdir(src):
                if name in skip_dirs:
                    continue
                s = os.path.join(src, name)
                d = os.path.join(dst, name)
                try:
                    if os.path.isdir(s):
                        if name in keep or True:
                            # 小目录整体复制，缓存类已被 skip
                            shutil.copytree(s, d, ignore=shutil.ignore_patterns(
                                "Cache", "Code Cache", "GPUCache", "Media Cache",
                                "Service Worker"))
                    elif name in keep or (len(name) < 40):
                        shutil.copy2(s, d)
                except Exception:
                    continue
            # 写个干净的首次运行标记，避免弹首次启动向导
            with open(os.path.join(dst, "First Run"), "w") as f:
                f.write("")
            _login_profile_cache["dir"] = dst
            return dst
        except Exception:
            shutil.rmtree(dst, ignore_errors=True)
            continue
    return ""


def fetch_html_via_browser(url: str, wait_ms: int = 9000,
                           mobile: bool = False, timeout: int = 45,
                           with_login: bool = True) -> str:
    """用本机 Chrome/Edge 无头模式渲染 url，返回渲染后的 DOM。

    策略：先用空白临时 profile 试；若被风控（验证码页），再带上本机
    已登录 profile（复制一份）重试。任何失败返回空串。
    """
    exe = find_browser_exe()
    if not exe:
        return ""
    import subprocess
    import tempfile
    import shutil

    ua = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
          "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
          "Mobile/15E148 Safari/604.1") if mobile else (
          "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 "
          "Safari/537.36")

    def _run(profile: str) -> str:
        cmd = [
            exe,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--disable-extensions",
            "--disable-popup-blocking",
            "--user-data-dir=" + profile,
            "--window-size=1280,900",
            "--user-agent=" + ua,
            "--virtual-time-budget=%d" % wait_ms,
            "--dump-dom",
            url,
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            return ""
        return (proc.stdout or b"").decode("utf-8", "ignore")

    # 1) 空白 profile
    fresh = tempfile.mkdtemp(prefix="ls_browser_")
    try:
        html = _run(fresh)
    finally:
        shutil.rmtree(fresh, ignore_errors=True)
    if html and len(html) >= 5000 and "验证码中间页" not in html \
       and "captcha" not in html.lower():
        return html

    # 2) 带上已登录 profile
    if with_login:
        lp = _get_login_profile()
        if lp:
            html = _run(lp)
            if html and len(html) >= 5000:
                return html
    return ""


_browser_html_cache = {"url": "", "ts": 0.0, "html": ""}


def fetch_html_via_browser_cached(url: str, ttl: float = 60.0) -> str:
    """同上，但同一 url 在 ttl 秒内复用结果（轮询场景避免反复起浏览器）。"""
    import time
    now = time.time()
    if _browser_html_cache["url"] == url and \
       now - _browser_html_cache["ts"] < ttl and _browser_html_cache["html"]:
        return _browser_html_cache["html"]
    html = fetch_html_via_browser(url)
    if html:
        _browser_html_cache.update(url=url, ts=now, html=html)
    return html


if __name__ == "__main__":
    print("Windows:", _IS_WIN, "crypto:", _HAS_CRYPTO)
    c = get_douyin_cookies()
    print("cookies length:", len(c))
    print(c[:200] if c else "(empty)")
    print("browser exe:", find_browser_exe() or "(not found)")
