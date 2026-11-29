"""消息推送中心：多通道适配，失败自动重试。

通道全部走 HTTP，无第三方依赖。支持：
Server酱 / Bark / 钉钉机器人 / 企业微信机器人 / 飞书机器人 / Telegram / Gotify / 通用 Webhook
"""
import base64
import hashlib
import hmac
import json
import ssl
import threading
import time
import urllib.parse
import urllib.request


class Notifier:
    def __init__(self, cfg: dict, log=None):
        self.cfg = cfg
        self.log = log or (lambda msg, level="info": None)
        self._lock = threading.Lock()
        self._recent = {}   # 去重：key -> 时间戳

    # ------------------------------------------------------------ 对外
    def notify(self, event: str, title: str, body: str, link: str = "",
               room_key: str = "", dedupe: int = 60):
        """推送一条消息。event 为空表示强制推送。"""
        conf = self.cfg.get("notify") or {}
        if not conf.get("enabled", True):
            return
        events = conf.get("events") or []
        if event and event not in events:
            return

        # 去重窗口，避免断流重连刷屏
        if dedupe and room_key:
            key = "%s|%s" % (event, room_key)
            now = time.time()
            with self._lock:
                last = self._recent.get(key, 0)
                if now - last < dedupe:
                    return
                self._recent[key] = now

        channels = [c for c in (conf.get("channels") or []) if c.get("enabled", True)]
        if not channels:
            self.log("未配置推送通道，跳过通知：%s" % title, "debug")
            return
        for ch in channels:
            threading.Thread(target=self._send_with_retry,
                             args=(ch, title, body, link), daemon=True).start()

    def test(self, channel: dict) -> tuple:
        """测试单个通道，返回 (是否成功, 提示)。"""
        try:
            self._dispatch(channel, "LiveSentinel 测试通知",
                           "如果你看到这条消息，说明推送通道配置正确。")
            return True, "发送成功"
        except Exception as e:
            return False, str(e)

    # ------------------------------------------------------------ 内部
    def _send_with_retry(self, ch, title, body, link):
        delay = 2
        for attempt in range(3):
            try:
                self._dispatch(ch, title, body, link)
                self.log("推送成功 [%s] %s" % (ch.get("kind"), title), "debug")
                return
            except Exception as e:
                if attempt == 2:
                    self.log("推送失败 [%s] %s：%s" % (ch.get("kind"), title, e), "warn")
                    return
                time.sleep(delay)
                delay *= 3

    def _dispatch(self, ch: dict, title: str, body: str, link: str = ""):
        kind = (ch.get("kind") or "").lower()
        text = title if not body else "%s\n%s" % (title, body)
        if link:
            text += "\n%s" % link

        if kind == "serverchan":
            self._post_form("https://sctapi.ftqq.com/%s.send" % ch["token"],
                            {"title": title, "desp": body + ("\n" + link if link else "")})
        elif kind == "bark":
            base = (ch.get("url") or "https://api.day.app").rstrip("/")
            key = ch.get("key") or ch.get("token") or ""
            self._post_json("%s/%s" % (base, key),
                            {"title": title, "body": body, "url": link,
                             "group": "LiveSentinel"})
        elif kind == "dingtalk":
            url = ch["webhook"]
            secret = ch.get("secret")
            if secret:
                ts = str(round(time.time() * 1000))
                sign_raw = "%s\n%s" % (ts, secret)
                digest = hmac.new(secret.encode(), sign_raw.encode(),
                                  hashlib.sha256).digest()
                sign = urllib.parse.quote_plus(base64.b64encode(digest))
                url += "&timestamp=%s&sign=%s" % (ts, sign)
            payload = {"msgtype": "markdown",
                       "markdown": {"title": title, "text": self._md(title, body, link)}}
            self._post_json(url, payload)
        elif kind in ("wecom", "qiye"):
            payload = {"msgtype": "markdown",
                       "markdown": {"content": self._md(title, body, link)}}
            self._post_json(ch["webhook"], payload)
        elif kind == "feishu":
            payload = {"msg_type": "post",
                       "content": {"post": {"zh_cn": {
                           "title": title,
                           "content": [[{"tag": "text", "text": text}]]}}}}
            self._post_json(ch["webhook"], payload)
        elif kind == "telegram":
            self._post_json("https://api.telegram.org/bot%s/sendMessage" % ch["bot_token"],
                            {"chat_id": ch["chat_id"], "text": text,
                             "disable_web_page_preview": True})
        elif kind == "gotify":
            base = ch["url"].rstrip("/")
            url = "%s/message?token=%s" % (base, ch.get("token", ""))
            self._post_json(url, {"title": title, "message": body, "priority": 5})
        elif kind == "webhook":
            payload = {"event": "", "title": title, "body": body, "url": link,
                       "source": "LiveSentinel", "ts": int(time.time())}
            method = (ch.get("method") or "POST").upper()
            if method == "GET":
                self._get(ch["url"])
            else:
                self._post_json(ch["url"], payload)
        else:
            raise ValueError("未知的通道类型：%s" % kind)

    @staticmethod
    def _md(title: str, body: str, link: str) -> str:
        parts = ["### %s" % title, body]
        if link:
            parts.append("[点此进入直播间](%s)" % link)
        return "\n\n".join(p for p in parts if p)

    @staticmethod
    def _ctx():
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _post_json(self, url: str, payload: dict):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=15, context=self._ctx()) as r:
            return r.read()

    def _post_form(self, url: str, fields: dict):
        data = urllib.parse.urlencode(fields).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=15, context=self._ctx()) as r:
            return r.read()

    def _get(self, url: str):
        req = urllib.request.Request(url, headers={"User-Agent": "LiveSentinel"})
        with urllib.request.urlopen(req, timeout=15, context=self._ctx()) as r:
            return r.read()


CHANNEL_META = [
    {"kind": "serverchan", "label": "Server酱", "fields": ["token"],
     "hint": "SendKey，形如 SCTxxxxx", "url": "https://sct.ftqq.com/"},
    {"kind": "bark", "label": "Bark（iOS）", "fields": ["key", "url"],
     "hint": "key 为设备密钥；url 可留空用官方地址", "url": "https://bark.day.app/"},
    {"kind": "dingtalk", "label": "钉钉机器人", "fields": ["webhook", "secret"],
     "hint": "webhook 必填，secret 用于加签（可留空）", "url": ""},
    {"kind": "wecom", "label": "企业微信机器人", "fields": ["webhook"],
     "hint": "群机器人 Webhook 地址", "url": ""},
    {"kind": "feishu", "label": "飞书机器人", "fields": ["webhook"],
     "hint": "自定义机器人 Webhook 地址", "url": ""},
    {"kind": "telegram", "label": "Telegram", "fields": ["bot_token", "chat_id"],
     "hint": "Bot Token 与你的 Chat ID", "url": ""},
    {"kind": "gotify", "label": "Gotify（自建）", "fields": ["url", "token"],
     "hint": "服务器地址与应用 Token", "url": ""},
    {"kind": "webhook", "label": "通用 Webhook", "fields": ["url", "method"],
     "hint": "POST JSON 到指定地址，可对接自建系统", "url": ""},
]
