"""抖音直播解析器。

两条已验证的取流路径：
1. 直播间页面 SSR（React Flight 载荷）—— 按 web_rid（网址里那串数字）解析，
   在播时页面内嵌完整房间数据与多档 flv 拉流地址。
2. reflow/info 接口 —— 按数字 room_id 解析，同样返回房间数据与流地址。

解析结果统一收敛为 dict，上层（监控/录制）不感知平台差异。
"""
import gzip
import io
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from config import QUALITY_ORDER
import cdp_browser  # 驱动本机真实 Chrome 取页 / 一键登录抓态（标准库实现）

PAGE_URL = "https://live.douyin.com/%s"
API_URL = ("https://webcast.amemv.com/webcast/room/reflow/info/"
           "?aid=6383&app_id=6383&app_name=douyin_web&live_id=1"
           "&device_platform=web&room_id=%s")
# 遗留接口，无需签名，可用 sec_uid 换出昵称与抖音号
USER_INFO_API = "https://www.iesdouyin.com/web/api/v2/user/info/?sec_uid=%s"

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
             "Mobile/15E148 Safari/604.1")

STATUS_TEXT = {
    0: "未开播",
    1: "未开播",
    2: "直播中",
    3: "已结束",
    4: "已结束",
}


class ResolveError(Exception):
    """解析失败（网络异常、页面结构变化、房间不存在等）。"""


# ---------------------------------------------------------------- 工具函数

_ESC = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
        '"': '"', "'": "'", "\\": "\\", "/": "/", "u": "u"}


def _js_unescape(s: str) -> str:
    """还原 JS 字符串字面量里的转义（含 \\uXXXX）。"""
    out = []
    i = 0
    n = len(s)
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
            out.append(_ESC.get(nx, nx))
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _read_js_string(t: str, i: int):
    """从 t[i]=='"' 开始读取一个 JS 字符串，返回 (原始内容, 结束位置)。"""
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


def _walk(node):
    """递归遍历 JSON，产出所有 dict。"""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            for x in _walk(v):
                yield x
    elif isinstance(node, list):
        for v in node:
            for x in _walk(v):
                yield x


def _http_get(url: str, cfg: dict, referer: str = None,
              timeout: int = 15, ua: str = None, cookies: str = None) -> str:
    headers = {
        "User-Agent": ua or cfg.get("user_agent") or "Mozilla/5.0",
        "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept-Encoding": "gzip",
    }
    if referer:
        headers["Referer"] = referer
    if cookies:
        headers["Cookie"] = cookies
    req = urllib.request.Request(url, headers=headers)
    handlers = []
    proxy = (cfg.get("proxy") or "").strip()
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        # 未显式配置代理 → 强制直连，忽略「系统代理」。
        # 本机代理软件（Clash/V2Ray 等）挂掉或节点失效时，系统代理还在，
        # 会把所有请求都拖死（WinError 10061 积极拒绝）。抖音在国内，直连即可。
        handlers.append(urllib.request.ProxyHandler({}))
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
    return raw.decode("utf-8", "ignore")


# 浏览器 cookie 透传（绕过抖音风控）。
# 优先用「一键登录」抓到的登录态；否则退回 DPAPI 直读（新版 Chrome 常失效）。
def _cookies_for(cfg: dict) -> str:
    saved = (cfg.get("douyin_cookies") or "").strip()
    if saved:
        return saved
    if cfg.get("use_browser_cookies"):
        try:
            import bypass
            return bypass.get_cached_douyin_cookies()
        except Exception:
            return ""
    return ""


def _is_captcha_page(html: str) -> bool:
    """判断拿到的页面是不是抖音的「验证码中间页 / 风控页」。"""
    if not html:
        return False
    if "验证码中间页" in html:
        return True
    if "<title>验证码" in html:
        return True
    # 页面几乎只有 <div id="root"></div> 占位，没有任何房间数据
    if ("self.__pace_f" not in html) and ("id=\"root\"" in html) and \
       ("captcha" in html or "verify" in html or "slide" in html):
        return True
    return False


# ---------------------------------------------------------------- 输入解析

def analyze_input(text: str, cfg: dict = None) -> dict:
    """把用户粘贴的任何东西归一化成「固定直播间地址」。

    支持的输入：
      live.douyin.com/123456              → 直播间地址（数字即主播抖音号，固定）
      纯房间号 / 纯抖音号                   → 同上
      主播主页链接（douyin.com/user/...）    → 反查出抖音号，得到固定直播间
      v.douyin.com/xxxx                  → 短链，自动分辨是直播间分享还是主页分享
      19 位单场直播 ID                     → 能用，但会提示下次开播会变

    返回 dict：kind / rid / url / warning / sec_uid / nickname / owner_id
    """
    text = normalize_input(text)
    if not text:
        raise ResolveError("请输入直播间地址、主播主页链接或房间号")

    # ---- 1. 直接就是直播间网址 ----
    m = re.search(r"live\.douyin\.com/(?:u/)?([A-Za-z0-9_.\-]{2,30})", text)
    if m:
        return _plain_room(m.group(1), "")

    # ---- 2. 直接就是主播主页链接 ----
    m = re.search(r"(?:douyin\.com/user/|share/user/)([A-Za-z0-9_\-]{10,})", text)
    if m:
        return _from_profile(m.group(1), cfg,
                             "已通过主播主页链接查出固定房间号 %s，"
                             "它跟着主播走，开播多次也不用改。")

    # ---- 3. 短链：先跟随跳转，再判断落入哪种 ----
    # 裸 token（用户可能只粘贴了短码，也可能直接粘了抖音号）
    bare = bool(re.fullmatch(r"[A-Za-z0-9_.\-]{2,30}", text))
    if "v.douyin.com" in text or re.match(r"^https?://", text, re.I) or bare:
        try:
            final = _follow_short_link(text, cfg)
        except Exception:
            final = ""
        if final and text.isdigit():
            final = ""          # 纯数字不可能是短码，直接当房间号处理
        if final:
            m = re.search(r"live\.douyin\.com/(?:u/)?([A-Za-z0-9_.\-]{2,30})", final)
            if m:
                return _plain_room(
                    m.group(1),
                    "这是手机分享的短链，每场开播都会重新生成。"
                    "已解析出固定房间号 %s，建议以后直接用 "
                    "https://live.douyin.com/%s" % (m.group(1), m.group(1)))
            m = re.search(r"(?:douyin\.com/user/|share/user/)([A-Za-z0-9_\-]{10,})",
                          final)
            if m:
                return _from_profile(
                    m.group(1), cfg,
                    "这是主播主页的分享链接。已查出固定房间号 %s，"
                    "以后每次开播都会自动监控，不用再换链接。")
            if not bare:
                raise ResolveError(
                    "这个链接既不是直播间也不是主播主页：\n%s" % final[:120])
        # 短链没解析出东西：如果是裸 token，多半是抖音号，直接当房间号用
        if bare:
            return _plain_room(text, "")

    # ---- 4. 纯数字：区分钟情 ----
    m = re.search(r"[?&](?:room_id|web_rid|rid)=(\d{6,25})", text)
    rid = m.group(1) if m else (text if re.fullmatch(r"\d{6,25}", text) else None)
    if rid:
        return _plain_room(rid, "")

    raise ResolveError(
        "无法识别。可以粘贴这几种：\n"
        "· 直播间地址  https://live.douyin.com/123456\n"
        "· 主播主页分享链接（手机点分享复制的那条）\n"
        "· 纯房间号或抖音号")


def _plain_room(rid: str, warning: str) -> dict:
    """普通房间号 / 抖音号。纯数字且 18 位以上判定为「单场直播 ID」，会变。"""
    if rid.isdigit() and len(rid) >= 18:
        return {
            "kind": "room_id",
            "rid": rid,
            "url": PAGE_URL % rid,
            "sec_uid": "",
            "nickname": "",
            "owner_id": "",
            "warning": warning or (
                "这串 %d 位数字看起来是「单场直播 ID」，下一场开播就会变。\n\n"
                "建议改用固定的房间号：把主播主页的分享链接粘贴进来，"
                "工具会自动查出固定地址；或在浏览器打开直播间，"
                "地址栏 https://live.douyin.com/ 后面那串数字即是。" % len(rid)),
        }
    return {"kind": "web_rid", "rid": rid, "url": PAGE_URL % rid,
            "sec_uid": "", "nickname": "", "owner_id": "",
            "warning": warning}


def _from_profile(sec_uid: str, cfg: dict, warn_tpl: str) -> dict:
    prof = resolve_profile(sec_uid, cfg)
    warn = warn_tpl % prof["unique_id"] if "%s" in warn_tpl else warn_tpl
    return _profile_result(prof, "profile", warn)


def parse_room_input(text: str, cfg: dict = None):
    """兼容旧签名，返回 (kind, rid, url)。"""
    info = analyze_input(text, cfg)
    return info["kind"], info["rid"], info["url"]


def normalize_input(text: str) -> str:
    """从用户粘贴的内容里提取出真正的链接。

    手机 App 复制出来往往是一整段文案，例如：
      「长按复制此条消息，打开抖音搜索，查看TA的更多作品。 https://v.douyin.com/xxx/」
    也会遇到没带协议头的「v.douyin.com/xxx」。这里统一收拾干净。
    """
    t = (text or "").strip()
    # 带协议头的链接
    m = re.search(r"https?://[^\s\u4e00-\u9fff，,。；;、）)]+", t)
    if m:
        return m.group(0).strip().strip("\"'")
    # 不带协议头的域名形式
    m = re.search(r"(?:[\w\-]+\.)*(?:douyin|iesdouyin)\.com/[^\s\u4e00-\u9fff，,。；;、）)]*", t)
    if m:
        return "https://" + m.group(0)
    return t


def _follow_short_link(url: str, cfg: dict) -> str:
    """跟随短链跳转，返回最终地址。

    同一个 v.douyin.com 短链可能是两种东西：
      · 直播间分享 → 跳到 live.douyin.com/123456
      · 主页分享   → 跳到 iesdouyin.com/share/user/MS4wLjABAAAA...
    调用方按最终地址判断即可。
    """
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        if re.match(r"^(?:www\.|v\.)?(?:ies)?douyin\.com/", url, re.I):
            url = "https://" + url          # 已有域名，只补协议头
        else:
            url = "https://v.douyin.com/" + url.strip("/") + "/"   # 只有短码
    headers = {"User-Agent": (cfg or {}).get("user_agent") or MOBILE_UA}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.geturl()
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location")
        if loc:
            return loc
        raise ResolveError("短链解析失败：HTTP %s" % e.code)
    except Exception as e:
        raise ResolveError("短链解析失败：%s" % e)


def resolve_profile(sec_uid: str, cfg: dict) -> dict:
    """用主播 sec_uid 换出昵称、抖音号等信息。

    关键点：抖音号（unique_id）可以直接当直播间房间号用，
    即 https://live.douyin.com/{抖音号} 就是该主播的固定直播间。
    """
    url = USER_INFO_API % urllib.parse.quote(sec_uid)
    try:
        text = _http_get(url, cfg, referer="https://www.iesdouyin.com/",
                         ua=MOBILE_UA)
    except Exception as e:
        raise ResolveError("查询主播信息失败：%s" % e)
    try:
        data = json.loads(text)
    except Exception:
        raise ResolveError("主播信息接口返回异常")

    ui = data.get("user_info") or {}
    if not ui:
        raise ResolveError("没查到该主播，链接可能已失效")
    return {
        "sec_uid": ui.get("sec_uid") or sec_uid,
        "nickname": (ui.get("nickname") or "").strip(),
        "unique_id": str(ui.get("unique_id") or ""),
        "uid": str(ui.get("uid") or ""),
        "signature": ui.get("signature") or "",
        "followers": ui.get("mplatform_followers_count") or 0,
    }


def _profile_result(prof: dict, source: str, warn: str = "") -> dict:
    """把主播信息转成「直播间地址」形式的结果。"""
    uniq = (prof.get("unique_id") or "").strip()
    nick = prof.get("nickname") or "该主播"
    if not uniq or uniq == "0":
        raise ResolveError(
            "已识别出主播「%s」，但 TA 没有公开的抖音号，无法推出固定直播间地址。\n\n"
            "请改用直播间地址：打开该主播的直播间，"
            "地址栏 https://live.douyin.com/ 后面的那串数字就是。" % nick)
    return {
        "kind": "web_rid",
        "rid": uniq,
        "url": PAGE_URL % uniq,
        "sec_uid": prof.get("sec_uid") or "",
        "nickname": prof.get("nickname") or "",
        "owner_id": prof.get("uid") or "",
        "warning": warn,
        "profile": prof,
        "source": source,
    }


# ---------------------------------------------------------------- 页面解析

def _parse_page(html: str) -> dict:
    """从直播间 SSR 页面里提取房间数据。"""
    rooms = []
    # React Flight 流式载荷：self.__pace_f.push([1,"d:..."])
    for m in re.finditer(r"self\.__pace_f\.push\(\[(\d+),", html):
        j = m.end()
        if j >= len(html) or html[j] != '"':
            continue
        raw, _ = _read_js_string(html, j)
        if not raw:
            continue
        payload = _js_unescape(raw)
        # React Flight 载荷的类型前缀会变：旧版是 "d:"，2026-11 起抖音改成
        # "e:" 等。只认 "d:" 会把整段真实房间数据（roomInfo.room / stream_url）
        # 静默跳过，导致「明明在直播却判定未开播、不录」。统一剥掉 "<类型>:"
        # 再按 JSON 解析；解析失败时仍回退原始 payload。
        cands = []
        fm = re.match(r"^([A-Za-z0-9]{1,3}):(.*)$", payload, re.S)
        if fm:
            cands.append(fm.group(2))
        cands.append(payload)
        obj = None
        for cand in cands:
            try:
                obj = json.loads(cand)
                break
            except Exception:
                continue
        if obj is None:
            continue
        for d in _walk(obj):
            if "stream_url" in d and isinstance(d.get("stream_url"), dict):
                rooms.append(d)
            elif "id_str" in d and "status" in d and (
                    "title" in d or "owner" in d):
                rooms.append(d)

    # 旧版 SSR 数据格式兜底
    if not rooms:
        for key in ("RENDER_DATA", "_ROUTER_DATA", "SSR_RENDER_DATA"):
            for m in re.finditer(re.escape(key), html):
                seg = html[m.end():m.end() + 400000]
                seg = seg.replace('\\"', '"').replace("\\u0026", "&")
                for dm in re.finditer(r'\{"id_str":"\d+"', seg):
                    start = dm.start()
                    end = _match_brace(seg, start)
                    if end < 0:
                        continue
                    try:
                        rooms.append(json.loads(seg[start:end + 1]))
                    except Exception:
                        continue
    return _pick_room(rooms, html)


def _match_brace(text: str, start: int) -> int:
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _pick_room(rooms: list, html: str) -> dict:
    """从候选对象里挑出「最像当前直播间」的那个。"""
    best = None
    for r in rooms:
        su = r.get("stream_url") or {}
        flv = su.get("flv_pull_url") or {}
        has_stream = bool(flv or su.get("hls_pull_url_map"))
        # 优先带流地址的；其次 status 为 2 的
        score = 0
        if has_stream:
            score += 10
        if r.get("status") == 2:
            score += 5
        if r.get("title"):
            score += 2
        if (r.get("owner") or {}).get("nickname"):
            score += 2
        if best is None or score > best[0]:
            best = (score, r)

    if best is None or best[0] == 0:
        # 页面上没找到房间对象，退化为读标题，判定为未开播
        return {
            "live": False, "status": 0, "status_text": STATUS_TEXT[0],
            "title": _page_title(html), "author": "", "avatar": "",
            "room_id": "", "streams": {}, "default_quality": "", "user_count": "",
        }

    r = best[1]
    su = r.get("stream_url") or {}
    streams = {}
    for q, u in (su.get("flv_pull_url") or {}).items():
        if u:
            streams[q] = u
    if not streams:
        for q, u in (su.get("hls_pull_url_map") or {}).items():
            if u:
                streams[q] = u
    owner = r.get("owner") or {}

    status = r.get("status")
    live = bool(streams) or status == 2
    return {
        "live": live,
        "status": status if status is not None else (2 if live else 4),
        "status_text": STATUS_TEXT.get(status, "直播中" if live else "未开播"),
        "title": (r.get("title") or "").strip(),
        "author": (owner.get("nickname") or "").strip(),
        "owner_id": str(owner.get("id_str") or ""),
        "sec_uid": (owner.get("sec_uid") or "").strip(),
        "avatar": _first_url((owner.get("avatar_thumb") or {}).get("url_list")),
        "room_id": str(r.get("id_str") or ""),
        "user_count": _user_count(r),
        "streams": streams,
        "default_quality": su.get("default_resolution") or "",
    }


def _first_url(lst):
    if isinstance(lst, list) and lst:
        return lst[0]
    if isinstance(lst, str):
        return lst
    return ""


def _user_count(r: dict) -> str:
    stats = r.get("room_view_stats") or {}
    if stats.get("display_short"):
        return str(stats["display_short"])
    for k in ("user_count_str", "total_user_str"):
        if r.get(k):
            return str(r[k])
    return ""


def _page_title(html: str) -> str:
    for pat in (r'<meta[^>]+property="og:title"[^>]+content="([^"]{0,120})"',
                r"<title>([^<]{0,120})</title>"):
        m = re.search(pat, html)
        if m:
            return m.group(1).strip()
    return ""


# ---------------------------------------------------------------- 对外接口

def fetch_room(rid: str, cfg: dict, kind: str = None) -> dict:
    """查询房间状态。返回统一结构，失败时抛出 ResolveError。"""
    if kind is None:
        kind = "room_id" if rid.isdigit() and len(rid) >= 15 else "web_rid"

    cookies = _cookies_for(cfg)
    if kind == "room_id":
        try:
            return _fetch_by_api(rid, cfg, cookies)
        except ResolveError:
            return _fetch_by_page(rid, cfg, cookies)
    # web_rid：优先页面，失败时再用 reflow 接口兜底（部分账号 uid 即 room_id）
    try:
        return _fetch_by_page(rid, cfg, cookies)
    except ResolveError as e:
        if "风控" in str(e) or "验证码" in str(e):
            raise
        try:
            return _fetch_by_api(rid, cfg, cookies)
        except ResolveError:
            raise


def _fetch_by_api(room_id: str, cfg: dict, cookies: str = None) -> dict:
    url = API_URL % room_id
    try:
        text = _http_get(url, cfg, referer="https://live.douyin.com/",
                         cookies=cookies)
    except Exception as e:
        raise ResolveError("接口请求失败：%s" % e)
    try:
        data = json.loads(text)
    except Exception:
        raise ResolveError("接口返回非 JSON")

    room = (data.get("data") or {}).get("room")
    if not room:
        msg = (data.get("data") or {}).get("message") or "未返回房间数据"
        raise ResolveError(msg)

    su = room.get("stream_url") or {}
    streams = {q: u for q, u in (su.get("flv_pull_url") or {}).items() if u}
    if not streams:
        streams = {q: u for q, u in (su.get("hls_pull_url_map") or {}).items() if u}
    owner = room.get("owner") or {}
    status = room.get("status")
    live = bool(streams) or status == 2

    return {
        "live": live,
        "status": status if status is not None else (2 if live else 4),
        "status_text": STATUS_TEXT.get(status, "直播中" if live else "未开播"),
        "title": (room.get("title") or "").strip(),
        "author": (owner.get("nickname") or "").strip(),
        "owner_id": str(owner.get("id_str") or ""),
        "sec_uid": (owner.get("sec_uid") or "").strip(),
        "avatar": _first_url((owner.get("avatar_thumb") or {}).get("url_list")),
        "room_id": str(room.get("id_str") or room_id),
        "user_count": _user_count(room),
        "streams": streams,
        "default_quality": su.get("default_resolution") or "",
    }


def _fetch_by_page(web_rid: str, cfg: dict, cookies: str = None) -> dict:
    url = PAGE_URL % web_rid
    try:
        html = _http_get(url, cfg, cookies=cookies)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ResolveError("直播间不存在（404）")
        raise ResolveError("页面请求失败：HTTP %s" % e.code)
    except Exception as e:
        raise ResolveError("页面请求失败：%s" % e)

    # 风控验证码页：先用本机无头浏览器（真浏览器指纹）重取一次
    if _is_captcha_page(html):
        html = _fetch_via_local_browser(url, cfg)

    if not html or _is_captcha_page(html):
        # CDP 真浏览器渲染兜底（带登录态注入；对验证码页/空壳页都有效）
        binfo = _probe_via_browser(url, cfg)
        if binfo:
            binfo["web_rid"] = web_rid
            if not binfo.get("room_id"):
                binfo["room_id"] = web_rid
            return binfo
        ck = cookies if cookies is not None else (cfg.get("douyin_cookies") or "")
        no_login = ("sessionid=" not in ck) and ("sid_tt=" not in ck)
        if no_login:
            hint = ("· 当前保存的抖音登录态无效（缺 sessionid）→ 请点「设置 → 登录抖音」"
                    "重新扫码，等软件提示「登录成功」后再试；\n")
        else:
            hint = ("· 确认浏览器里能正常打开这个直播间（有时是 IP 被打标，换网络可解）；\n")
        raise ResolveError(
            "抖音返回了「验证码中间页」（风控拦截），无法读取直播状态。\n\n"
            "已尝试：直接请求 → 浏览器登录态 cookie → 本机浏览器渲染，均被拦。\n"
            "可以尝试：\n" + hint +
            "· 稍等几分钟再探测（风控通常是暂时的）。")

    if len(html) < 5000:
        raise ResolveError("页面内容异常，可能被风控拦截")

    info = _parse_page(html)
    if not info.get("live") and not info.get("streams"):
        # 新版风控：SSR 页不含房间数据（空壳页）→ 用本机真浏览器渲染兜底
        binfo = _probe_via_browser(url, cfg)
        if binfo:
            info = binfo
    info["web_rid"] = web_rid
    if not info.get("room_id"):
        info["room_id"] = web_rid
    return info


def _fetch_via_local_browser(url: str, cfg: dict) -> str:
    """用本机真实 Chrome（CDP）渲染页面，绕过脚本风控。
    若已保存抖音登录态则注入，绝大多数情况能过验证码页。失败返回空串。
    """
    try:
        return cdp_browser.fetch_html(url, cookie_str=(cfg.get("douyin_cookies") or "").strip())
    except Exception:
        return ""


# ---------------------------------------------------------- 渲染兜底探测
# 2026-10-29 起抖音风控收紧：无登录/游客 SSR 页一律返回空壳（roomStore.roomInfo
# 为空、pace_f 无房间对象、reflow API 报 Request params error），HTTP 探测彻底
# 失效。兜底方案：CDP 驱动本机真实浏览器渲染直播间页（注入已保存登录态 cookie），
# 页面水合后 DOM 里会嵌入带转义的完整房间 JSON（含 flv_pull_url 画质分级），
# 从中提取出与旧接口一致的结构。实测可行（2026-10-29）。

_probe_lock = threading.Lock()
_probe_cache = {"url": "", "ts": 0.0, "info": None}


def _fallback_log(msg: str):
    """渲染兜底诊断日志：写文件。

    ⚠️ 绝对不能用 print——服务以 pythonw 无窗口运行时 stdout 是启动器挂的
    管道，管道被回收后再 print 会抛 OSError [Errno 22] Invalid argument，
    且会从 except 处理器里炸出去绕过所有 try（2026-10-29 踩过）。"""
    try:
        import os
        from config import DATA_DIR
        with open(os.path.join(DATA_DIR, "render_fallback.log"), "a",
                  encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _room_info_from_obj(r: dict) -> dict:
    """把单个房间对象转成统一 info 结构（_pick_room 的单房间版）。"""
    su = r.get("stream_url") or {}
    streams = {}
    for q, u in (su.get("flv_pull_url") or {}).items():
        if u:
            streams[q] = u
    if not streams:
        for q, u in (su.get("hls_pull_url_map") or {}).items():
            if u:
                streams[q] = u
    owner = r.get("owner") or {}
    status = r.get("status")
    live = bool(streams) or status == 2
    return {
        "live": live,
        "status": status if status is not None else (2 if live else 4),
        "status_text": STATUS_TEXT.get(status, "直播中" if live else "未开播"),
        "title": (r.get("title") or "").strip(),
        "author": (owner.get("nickname") or "").strip(),
        "owner_id": str(owner.get("id_str") or ""),
        "sec_uid": (owner.get("sec_uid") or "").strip(),
        "avatar": _first_url((owner.get("avatar_thumb") or {}).get("url_list")),
        "room_id": str(r.get("id_str") or ""),
        "user_count": _user_count(r),
        "streams": streams,
        "default_quality": su.get("default_resolution") or "",
    }


def _extract_room_from_rendered(html: str):
    """从渲染后的 DOM 里提取房间对象（转义 JSON 形式嵌入）。

    新版 DOM 中流数据挂在 `h264Stream/h265Stream.flv_pull_url` 下（内层对象
    可直接 json.loads，含 flv_pull_url 画质分级 + default_resolution）；
    外层房间对象因双重转义解不开，标题/主播名退化用页面 <title>。"""
    if not html:
        return None
    page_title = _page_title(html) or ""
    author = ""
    m = re.match(r"^(.*?)的抖音直播间", page_title)
    if m:
        author = m.group(1).strip()
    for m2 in re.finditer(r"flv_pull_url", html):
        i = m2.start()
        win = html[max(0, i - 80000): i + 40000]
        u = win.replace('\\"', '"').replace("\\u0026", "&")
        pos = u.find('"flv_pull_url"')
        p = pos
        tries = 0
        while p >= 0 and tries < 80:
            p = u.rfind("{", 0, p)
            if p < 0:
                break
            end = _match_brace(u, p)
            if end < 0:
                break
            try:
                obj = json.loads(u[p:end + 1])
            except Exception:
                tries += 1
                continue
            if not isinstance(obj, dict):
                tries += 1
                continue
            if obj.get("stream_url"):
                info = _room_info_from_obj(obj)
                if info.get("streams"):
                    info.setdefault("title", author)
                    info.setdefault("author", author)
                    return info
            su = obj.get("flv_pull_url")
            if isinstance(su, dict) and su:
                streams = {q: x for q, x in su.items() if x}
                if streams:
                    return {
                        "live": True, "status": 2, "status_text": "直播中",
                        "title": author, "author": author,
                        "owner_id": "", "sec_uid": "", "avatar": "",
                        "room_id": "",
                        "user_count": "",
                        "streams": streams,
                        "default_quality": obj.get("default_resolution") or "",
                    }
            tries += 1
    return None


def _render_page_via_cdp(url: str, cfg: dict) -> str:
    """CDP 驱动本机真实浏览器渲染 url，返回水合后的 outerHTML。失败返回空串。"""
    base = cdp_browser._ensure_browser()
    if not base:
        return ""
    import urllib.request as _ur
    try:
        ver = json.loads(_ur.urlopen(base + "/json/version", timeout=10).read().decode())
        bws = ver.get("webSocketDebuggerUrl")
        if not bws:
            return ""
        sock = cdp_browser._WS(bws, timeout=40)
    except Exception:
        return ""
    mid = [0]

    def _cmd(method, params=None, session=None, tmo=20):
        mid[0] += 1
        payload = {"id": mid[0], "method": method}
        if params:
            payload["params"] = params
        if session:
            payload["sessionId"] = session
        sock.send(json.dumps(payload))
        deadline = time.time() + tmo
        while time.time() < deadline:
            try:
                line = sock.recv()
            except Exception:
                return None
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("id") == mid[0]:
                return obj
        return None

    try:
        cr = _cmd("Target.createTarget", {"url": "about:blank"})
        tid = (cr or {}).get("result", {}).get("targetId")
        if not tid:
            return ""
        try:
            at = _cmd("Target.attachToTarget", {"targetId": tid, "flatten": True})
            sid = (at or {}).get("result", {}).get("sessionId")
            if not sid:
                return ""
            _cmd("Page.enable", session=sid)
            _cmd("Runtime.enable", session=sid)
            _cmd("Network.enable", session=sid)
            ck = _cookies_for(cfg)
            for part in (ck or "").split(";"):
                kv = part.strip().split("=", 1)
                if len(kv) == 2:
                    _cmd("Network.setCookie",
                         {"name": kv[0], "value": kv[1],
                          "domain": ".douyin.com", "path": "/"},
                         session=sid, tmo=8)
            _cmd("Page.navigate", {"url": url}, session=sid)
            ready = False
            for _ in range(25):
                time.sleep(1)
                r = _cmd("Runtime.evaluate",
                         {"expression": "document.readyState", "returnByValue": True},
                         session=sid, tmo=6)
                v = (((r or {}).get("result", {}).get("result", {}) or {})
                     .get("value") or "")
                if v == "complete":
                    ready = True
                    break
                if v == "interactive":
                    # 无头模式下直播页有持续加载的媒体流，可能永远到不了
                    # complete；HTML 足够大即视为就绪
                    r2 = _cmd("Runtime.evaluate",
                              {"expression": "document.documentElement"
                                             ".outerHTML.length",
                               "returnByValue": True}, session=sid, tmo=8)
                    if (((r2 or {}).get("result", {}).get("result", {}) or {})
                            .get("value") or 0) > 200000:
                        ready = True
                        break
            if not ready:
                return ""
            time.sleep(5)  # 等客户端拉取房间数据（水合）
            big = _cmd("Runtime.evaluate",
                       {"expression": "document.documentElement.outerHTML",
                        "returnByValue": True}, session=sid, tmo=30)
            return (((big or {}).get("result", {}).get("result", {}) or {})
                    .get("value", "") or "")
        finally:
            try:
                _cmd("Target.closeTarget", {"targetId": tid}, tmo=5)
            except Exception:
                pass
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _probe_via_browser(url: str, cfg: dict):
    """渲染兜底探测入口。成功返回 info dict，失败返回 None。
    同一 url 50 秒内复用缓存（探测轮询约 60 秒一次，避免反复起渲染）。"""
    now = time.time()
    if _probe_cache["url"] == url and _probe_cache["info"] is not None \
            and now - _probe_cache["ts"] < 50:
        return _probe_cache["info"]
    with _probe_lock:
        now = time.time()
        if _probe_cache["url"] == url and _probe_cache["info"] is not None \
                and now - _probe_cache["ts"] < 50:
            return _probe_cache["info"]
        try:
            t0 = time.time()
            html = _render_page_via_cdp(url, cfg)
            info = _extract_room_from_rendered(html) if html else None
            _fallback_log("%s -> %d bytes, %s, %.1fs"
                          % (url, len(html or ""), "hit" if info else "miss",
                             time.time() - t0))
        except Exception as e:
            _fallback_log("%s ERROR: %s" % (url, e))
            info = None
        if info is not None:
            _probe_cache.update(url=url, ts=now, info=info)
        return info


def pick_stream(streams: dict, quality: str):
    """按清晰度偏好挑选一条流地址。返回 (档位名, 地址)。"""
    if not streams:
        return None, None
    quality = (quality or "AUTO").upper()
    if quality == "AUTO":
        for q in QUALITY_ORDER:
            if streams.get(q):
                return q, streams[q]
        k = sorted(streams.keys())[0]
        return k, streams[k]
    if streams.get(quality):
        return quality, streams[quality]
    # 指定档位没有，退到更低的档
    try:
        idx = QUALITY_ORDER.index(quality)
    except ValueError:
        idx = 0
    for q in QUALITY_ORDER[idx:]:
        if streams.get(q):
            return q, streams[q]
    for q in QUALITY_ORDER:
        if streams.get(q):
            return q, streams[q]
    k = sorted(streams.keys())[0]
    return k, streams[k]
