"""弹幕（直播聊天）捕获。

抖音直播间聊天消息走一条独立的长连接，文本藏在 protobuf 里。
本模块的做法：
1. 从直播间页面（开播时）解析出进房所需的参数：
   webcast room_id、cursor、signature、internal_ext。
2. 轮询 webcast3.douyin.com/webcast/im/fetch/ 拉取消息。
3. 尽力从 protobuf payload 里抽取可读文本，按事件类型回传给 UI。

说明：抖音会对弹幕签名做风控，页面提供的 signature 在多数情况下可用，
但若房间未开播或页面结构变化，会拿不到参数（届时面板会提示）。
这是「尽力识别」，不保证 100% 结构化。
"""
import base64
import json
import re
import ssl
import threading
import time
import gzip
import io
import urllib.error
import urllib.parse
import urllib.request

import config


CHAT_API = "https://webcast3.douyin.com/webcast/im/fetch/"

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
             "Mobile/15E148 Safari/604.1")

# 事件类型 -> 中文标签（用于弹幕面板归类显示）
METHOD_LABEL = {
    "WebcastChatMessage": "弹幕",
    "WebcastGiftMessage": "礼物",
    "WebcastMemberMessage": "进房",
    "WebcastLikeMessage": "点赞",
    "WebcastSocialMessage": "关注",
    "WebcastEmojiChatMessage": "表情",
    "WebcastRoomUserSeqMessage": "人数",
    "WebcastFansclubMessage": "粉丝团",
    "WebcastActivityEmojiMessage": "表情",
    "WebcastRoomStatsMessage": "统计",
}


# ---------------------------------------------------------------- HTTP
def _http_get(url, cfg, referer=None, timeout=15, ua=None, cookies=None):
    headers = {
        "User-Agent": ua or cfg.get("user_agent") or "Mozilla/5.0",
        "Accept": "application/json,text/plain,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept-Encoding": "gzip",
        "Referer": referer or "https://live.douyin.com/",
    }
    if cookies:
        headers["Cookie"] = cookies
    req = urllib.request.Request(url, headers=headers)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    handlers = []
    proxy = (cfg.get("proxy") or "").strip()
    if proxy:
        handlers.append(urllib.request.ProxyHandler(
            {"http": proxy, "https": proxy}))
    else:
        # 未显式配置代理 → 强制直连，忽略系统代理（代理软件挂掉时不至于全废）
        handlers.append(urllib.request.ProxyHandler({}))
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
    return raw.decode("utf-8", "ignore")


# ---------------------------------------------------------------- 页面解析
def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            for x in _walk(v):
                yield x
    elif isinstance(node, list):
        for v in node:
            for x in _walk(v):
                yield x


def _read_js_string(t, i):
    i += 1
    out = []
    n = len(t)
    while i < n:
        c = t[i]
        if c == "\\":
            out.append(c)
            if i + 1 < n:
                out.append(t[i + 1])
            i += 2
            continue
        if c == '"':
            return "".join(out), i + 1
        out.append(c)
        i += 1
    return None, -1


def _js_unescape(s):
    out = []
    i = 0
    n = len(s)
    table = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
             '"': '"', "'": "'", "\\": "\\", "/": "/"}
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nx = s[i + 1]
            if nx == "u" and i + 6 <= n:
                try:
                    out.append(chr(int(s[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append(table.get(nx, nx))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _cookies_for(cfg):
    saved = (cfg.get("douyin_cookies") or "").strip()
    if saved:
        return saved
    if not cfg.get("use_browser_cookies"):
        return ""
    try:
        import bypass
        return bypass.get_cached_douyin_cookies()
    except Exception:
        return ""


def get_chat_params(web_rid, cfg):
    """从直播间页面拿到弹幕长连接参数。返回 dict 或 None。"""
    url = "https://live.douyin.com/%s" % web_rid
    try:
        html = _http_get(url, cfg, cookies=_cookies_for(cfg))
    except Exception:
        html = ""
    # 风控验证码页 / 空页：换本机无头浏览器渲染兜底
    try:
        import douyin
        if not html or douyin._is_captcha_page(html):
            html = douyin._fetch_via_local_browser(url, cfg) or html
    except Exception:
        pass
    if not html or len(html) < 5000:
        return None
    for m in re.finditer(r"self\.__pace_f\.push\(\[(\d+),", html):
        j = m.end()
        if j >= len(html) or html[j] != '"':
            continue
        raw, _ = _read_js_string(html, j)
        if not raw:
            continue
        payload = _js_unescape(raw)
        if payload.startswith("d:"):
            payload = payload[2:]
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        for d in _walk(obj):
            if "stream_url" in d and isinstance(d.get("stream_url"), dict):
                rid = d.get("id_str") or d.get("id")
                if not rid:
                    continue
                cursor = d.get("cursor")
                internal_ext = d.get("internal_ext")
                signature = d.get("signature")
                if not (cursor and internal_ext):
                    # 有些页面把这两个字段放在更外层，尝试全局搜
                    continue
                return {
                    "room_id": str(rid),
                    "cursor": cursor,
                    "signature": signature,
                    "internal_ext": internal_ext,
                }
    return None


# ---------------------------------------------------------------- protobuf 文本抽取
def _read_varint(b, i):
    shift = 0
    result = 0
    n = len(b)
    while i < n:
        byte = b[i]
        i += 1
        result |= (byte & 0x7f) << shift
        if not (byte & 0x80):
            return result, i
        shift += 7
        if shift > 63:
            return 0, -1
    return 0, -1


def _extract_strings(b):
    """遍历 protobuf，抽出所有长度限定（字符串）字段里的可读文本。"""
    out = []
    i = 0
    n = len(b)
    while i < n:
        key, i = _read_varint(b, i)
        if i < 0:
            break
        wt = key & 7
        if wt == 2:
            length, i = _read_varint(b, i)
            if i < 0 or i + length > n:
                break
            chunk = b[i:i + length]
            i += length
            try:
                s = chunk.decode("utf-8")
            except Exception:
                s = None
            if (s and re.search(r"[\u4e00-\u9fffA-Za-z0-9]", s)
                    and 1 <= len(s) <= 240):
                out.append(s)
        elif wt == 0:
            _, i = _read_varint(b, i)
            if i < 0:
                break
        elif wt == 5:
            i += 4
        elif wt == 1:
            i += 8
        else:
            break
    return out


def _pick_content(method, strings):
    if not strings:
        return None
    if method == "WebcastChatMessage":
        # 弹幕正文通常是最长的那串可见文本
        cand = sorted(strings, key=len, reverse=True)
        return cand[0]
    # 其它事件：取前几条有意义文本拼一下
    return " | ".join(strings[:3])


# ---------------------------------------------------------------- 后台捕获线程
class ChatWatcher(threading.Thread):
    """单个直播间的弹幕捕获线程。"""

    def __init__(self, web_rid, cfg, on_message):
        super().__init__(daemon=True)
        self.web_rid = web_rid
        self.cfg = cfg
        self.on_message = on_message  # callable(label, text)
        self._stop = threading.Event()
        self._params = None

    def stop(self):
        self._stop.set()

    @property
    def stopped(self):
        return self._stop.is_set()

    def run(self):
        backoff = 0
        while not self._stop.is_set():
            if not self._params:
                self._params = get_chat_params(self.web_rid, self.cfg)
                if not self._params:
                    if self.on_message:
                        self.on_message("系统",
                                        "（未取到弹幕参数，房间可能未开播）")
                    self._sleep(15)
                    continue
            try:
                self._poll_once()
            except Exception as e:
                if self.on_message:
                    self.on_message("系统", "弹幕连接异常：%s" % e)
                self._params = None
                backoff = min(backoff + 4, 30)
                self._sleep(backoff)
            else:
                backoff = 0

    def _poll_once(self):
        p = self._params
        qs = {
            "app_name": "douyin_web",
            "version_code": "180800",
            "webcast_sdk_version": "1.3.0",
            "update_version_code": "1.3.0",
            "device_platform": "web",
            "room_id": p["room_id"],
            "cursor": p.get("cursor") or "",
            "signature": p.get("signature") or "",
            "internal_ext": p.get("internal_ext") or "",
            "user_id": "0",
            "im_version": "1",
            "release_version": "0",
            "tz_name": "Asia/Shanghai",
            "live_id": "1",
        }
        url = CHAT_API + "?" + urllib.parse.urlencode(qs)
        text = _http_get(url, self.cfg, timeout=20, ua=MOBILE_UA,
                         cookies=_cookies_for(self.cfg))
        data = json.loads(text)
        for item in (data.get("data") or []):
            method = item.get("method") or ""
            label = METHOD_LABEL.get(method, method or "消息")
            payload = item.get("payload") or ""
            _, strings = self._decode(payload)
            content = _pick_content(method, strings)
            if content:
                self.on_message(label, content)
        # 推进游标，避免重复拉取
        if data.get("cursor"):
            self._params["cursor"] = data["cursor"]
        if data.get("internal_ext"):
            self._params["internal_ext"] = data["internal_ext"]
        interval = float(data.get("fetch_interval") or 0)
        interval = max(1.0, min(interval, 10.0)) if interval else 2.0
        self._sleep(interval)

    @staticmethod
    def _decode(payload_b64):
        try:
            raw = base64.b64decode(payload_b64)
        except Exception:
            return None, []
        return None, _extract_strings(raw)

    def _sleep(self, sec):
        self._stop.wait(sec)
