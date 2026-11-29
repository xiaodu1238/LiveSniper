"""配置管理：加载、保存、默认值。全部落在本地 JSON 文件，原子写入。

打包成 exe 后有两套路径，必须分清：
- BASE_DIR     可写目录。exe 模式下是 exe 所在目录（无写权限时退到 %APPDATA%）。
               配置、录像、日志都放这里，绝不能放到 PyInstaller 的临时解压目录，
               否则程序一退出数据就没了。
- RESOURCE_DIR 只读资源目录。exe 模式下是临时解压目录（sys._MEIPASS），
               用来读取随包打进去的 web/index.html。
"""
import json
import os
import sys
import time
import uuid


def _writable(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
        return True
    except Exception:
        return False


def _resolve_base_dir() -> str:
    if getattr(sys, "frozen", False):
        # 打包后：优先 exe 同目录，便于绿色部署；不可写则退到用户目录
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        if _writable(exe_dir):
            return exe_dir
        alt = os.path.join(os.environ.get("APPDATA")
                           or os.path.expanduser("~"), "LiveSentinel")
        os.makedirs(alt, exist_ok=True)
        return alt
    return os.path.dirname(os.path.abspath(__file__))


VERSION = "1.6"

BASE_DIR = _resolve_base_dir()
RESOURCE_DIR = getattr(sys, "_MEIPASS",
                       os.path.dirname(os.path.abspath(__file__)))
FROZEN = bool(getattr(sys, "frozen", False))

DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
LOG_PATH = os.path.join(DATA_DIR, "livesentinel.log")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 清晰度档位，从高到低
QUALITY_ORDER = ["FULL_HD1", "HD1", "SD1", "SD2"]
QUALITY_LABEL = {
    "FULL_HD1": "原画",
    "HD1": "高清",
    "SD1": "标清",
    "SD2": "流畅",
    "AUTO": "自动（选最高）",
}

DEFAULT_CONFIG = {
    "record_dir": os.path.join(BASE_DIR, "recordings"),
    "ffmpeg": "ffmpeg",
    "interval": 30,          # 轮询间隔（秒）
    "jitter": 0.3,           # 轮询抖动比例，避免固定频率
    "quality": "AUTO",       # 全局默认清晰度
    "segment_seconds": 1800,  # 中间分片时长
    "max_concurrent": 3,     # 最大并发录制路数
    "keep_parts": False,     # 是否保留中间分片
    "stall_timeout": 25,     # 文件多久无增长判定断流（秒）
    "max_retries": 8,        # 单场最大重连次数
    "min_free_gb": 5,        # 磁盘余量下限
    "user_agent": USER_AGENT,
    "proxy": "",             # 例如 http://127.0.0.1:7890
    "use_browser_cookies": True,  # 复用本机已登录 Chrome/Edge 的抖音 cookie，绕过风控
    "douyin_cookies": "",    # 「一键登录」抓到的抖音登录态（sessionid 等），优先于上面的直读
    "autostart": False,      # 启动后自动开始监控
    "notify": {
        "enabled": True,
        "events": ["live_start", "record_done", "record_failed",
                   "identity_changed"],
        "channels": [],
    },
    "rooms": [],
}


def ensure_dirs():
    os.makedirs(DATA_DIR, exist_ok=True)


def _merge_defaults(cfg: dict) -> dict:
    """补齐缺失的顶层与嵌套字段，兼容旧配置文件。"""
    for k, v in DEFAULT_CONFIG.items():
        if k not in cfg:
            cfg[k] = json.loads(json.dumps(v))
        elif isinstance(v, dict) and isinstance(cfg.get(k), dict):
            for kk, vv in v.items():
                cfg[k].setdefault(kk, json.loads(json.dumps(vv)))
    cfg.setdefault("rooms", [])
    for r in cfg["rooms"]:
        r.setdefault("quality", "")
        r.setdefault("enabled", True)
        r.setdefault("danmaku", False)
        r.setdefault("schedule", {"days": [], "windows": []})
        r.setdefault("note", "")
        if not r.get("id"):
            r["id"] = uuid.uuid4().hex[:12]
    return cfg


def load() -> dict:
    ensure_dirs()
    if not os.path.exists(CONFIG_PATH):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        save(cfg)
        return cfg
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        # 配置损坏时备份并重建，避免程序起不来
        try:
            os.replace(CONFIG_PATH, CONFIG_PATH + ".bad")
        except Exception:
            pass
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        save(cfg)
        return cfg
    return _merge_defaults(cfg)


def save(cfg: dict) -> None:
    ensure_dirs()
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)  # 原子替换，断电不会写坏配置


def new_room(web_rid: str, name: str = "", url: str = "", quality: str = "",
             days=None, windows=None, note: str = "") -> dict:
    return {
        "id": uuid.uuid4().hex[:12],
        "web_rid": web_rid,
        "name": name or web_rid,
        "url": url or ("https://live.douyin.com/%s" % web_rid),
        "quality": quality or "",
        "enabled": True,
        "danmaku": False,
        "note": note,
        "schedule": {"days": days or [], "windows": windows or []},
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def in_window(schedule: dict, ts: float = None) -> bool:
    """判断当前时间是否处于该房间的监控窗口内。空配置=全天监控。"""
    if not schedule:
        return True
    days = schedule.get("days") or []
    windows = schedule.get("windows") or []
    t = time.localtime(ts) if ts else time.localtime()
    # struct_time.tm_wday 周一=0，转成 ISO 星期：周一=1 ... 周日=7
    weekday = t.tm_wday + 1
    if days and weekday not in days:
        return False
    if not windows:
        return True
    hm = "%02d:%02d" % (t.tm_hour, t.tm_min)
    for w in windows:
        if not w or len(w) < 2:
            continue
        start, end = w[0], w[1]
        if start <= end:
            if start <= hm <= end:
                return True
        else:  # 跨天窗口，如 22:00 - 02:00
            if hm >= start or hm <= end:
                return True
    return False


def free_gb(path: str) -> float:
    try:
        import shutil
        os.makedirs(path, exist_ok=True)
        return shutil.disk_usage(path).free / (1024 ** 3)
    except Exception:
        return 999.0


def human_size(n: int) -> str:
    if not n:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0
    return "%.1f PB" % n


def human_duration(sec: int) -> str:
    sec = int(sec or 0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%d小时%d分" % (h, m)
    if m:
        return "%d分%d秒" % (m, s)
    return "%d秒" % s
