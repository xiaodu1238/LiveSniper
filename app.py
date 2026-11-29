"""直播哨兵 LiveSentinel —— 抖音直播监控与自动录制

用法：
    python app.py                  启动控制台并打开浏览器
    python app.py --start          启动后立即开始监控
    python app.py --no-browser     不自动打开浏览器
    python app.py --port 8765      指定控制台端口
    python app.py --check <地址>   只探测一个直播间，不启动控制台

打包成 exe 后双击即可运行：配置、录像、日志都写在 exe 同目录的 data / recordings。
"""
import argparse
import os
import sys
import time
import msvcrt  # noqa: E402  Windows 文件锁，用于跨解释器单实例互斥

# 保证以任意工作目录运行时都能找到同目录模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config            # noqa: E402
import douyin            # noqa: E402
import recorder          # noqa: E402
from monitor import Logger, Monitor   # noqa: E402
from server import ConsoleServer      # noqa: E402


# 打包成「无控制台」exe 后 sys.stdout/stderr 为 None，直接 print 会抛异常
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


def out(msg=""):
    try:
        print(msg)
    except Exception:
        pass


def msgbox(text: str, title: str = "直播哨兵 LiveSentinel", error: bool = True):
    """系统对话框。无控制台运行时，用户否则看不到任何提示。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, str(text), str(title),
                                         0x10 if error else 0x40)
    except Exception:
        out(text)


def fatal(msg: str, title: str = "直播哨兵 LiveSentinel"):
    msgbox(msg, title, error=True)


def already_running(port: int) -> bool:
    """检测本机是否已经有一个控制台在跑。

    多个实例同时轮询会互相抢端口/浏览器，出现「不停弹浏览器」等怪象，
    所以重复启动时直接退出，而不是自动换端口再起一个。
    """
    try:
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:%d/api/state" % port, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


# 跨解释器（buildvenv / 系统 python3.13 都能用）的单实例文件锁句柄
_INSTANCE_LOCK = None


def hold_instance_lock() -> bool:
    """用文件锁做硬互斥，确保同一时刻只有一个 app.py 实例在跑。

    already_running() 仅靠 HTTP 探测，在系统代理干扰或启动竞态下会误判，
    导致多个 app.py 同时 bind 8765、抢端口甚至重复录制。这里再加一把文件锁：
    无论用哪个解释器启动，拿不到锁就说明已有实例持有，直接退出。
    锁随进程退出自动释放，无需手动清理。
    """
    global _INSTANCE_LOCK
    lock_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             ".live_sentinel.lock")
    try:
        _INSTANCE_LOCK = open(lock_path, "w")
        msvcrt.locking(_INSTANCE_LOCK.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except Exception:
        try:
            if _INSTANCE_LOCK:
                _INSTANCE_LOCK.close()
        except Exception:
            pass
        _INSTANCE_LOCK = None
        return False


BANNER = r"""
  __   _  _        ___         _          _
 |  | | || | ___  / __| ___ _ | |_ _ _  _(_)_ _ ___
 |  |_| || ||___| \__ \/ -_) ||  _| ' \| | ' \___|
 |____|\_,_|      |___/\___|\__|\__|_||_|_|_||_|   v1.0
"""


def check_one(addr: str, cfg: dict):
    """命令行单次探测，用于验证地址是否可用。
    exe（无控制台）模式下结果用对话框展示。"""
    lines = []

    def emit(m=""):
        lines.append(str(m))
        out(m)

    def done(code):
        if config.FROZEN:
            msgbox("\n".join(lines), "直播间探测结果", error=(code != 0))
        return code

    try:
        kind, rid, url = douyin.parse_room_input(addr, cfg)
    except Exception as e:
        emit("解析失败：%s" % e)
        return done(2)
    emit("房间标识：%s（%s）" % (rid, "数字房间号" if kind == "room_id" else "网页房间号"))
    try:
        info = douyin.fetch_room(rid, cfg, kind)
    except Exception as e:
        emit("查询失败：%s" % e)
        return done(1)
    emit("状态    ：%s" % info.get("status_text"))
    emit("主播    ：%s" % (info.get("author") or "-"))
    emit("标题    ：%s" % (info.get("title") or "-"))
    emit("在线人数：%s" % (info.get("user_count") or "-"))
    streams = info.get("streams") or {}
    if streams:
        emit("可用清晰度：")
        for k in config.QUALITY_ORDER:
            if streams.get(k):
                emit("  %-9s %s" % (k, config.QUALITY_LABEL.get(k, "")))
        q, u = douyin.pick_stream(streams, cfg.get("quality") or "AUTO")
        emit("将使用：%s" % config.QUALITY_LABEL.get(q, q))
        emit("")
        emit("流地址（前 100 字符）：")
        emit(streams.get(q, "")[:100] + "...")
    else:
        emit("当前没有可用流（未开播或已下播）")
    return done(0)


def run(args) -> int:
    cfg = config.load()

    if args.check:
        return check_one(args.check, cfg)

    _port = args.port or 8765
    if not hold_instance_lock():
        out("直播哨兵已在运行（单实例锁被占用）： http://127.0.0.1:%d/" % _port)
        out("（无需重复启动；若要重启，请先在控制台点「退出程序」）")
        return 0
    if already_running(_port):
        out("直播哨兵已在运行： http://127.0.0.1:%d/" % _port)
        out("（无需重复启动；若要重启，请先在控制台点「退出程序」）")
        return 0

    out(BANNER)
    log = Logger(config.LOG_PATH)
    log("程序启动（%s）" % ("exe" if config.FROZEN else "源码"))
    out("  数据目录 : %s" % config.BASE_DIR)

    ok, msg = recorder.ffmpeg_ok(cfg)
    if ok:
        out("  FFmpeg   : %s" % msg[:70])
        log("FFmpeg 自检通过：%s" % msg[:70])
    else:
        out("  [警告] FFmpeg 不可用：%s" % msg)
        log("FFmpeg 不可用：%s" % msg, "error")
    free = config.free_gb(cfg.get("record_dir") or "")
    out("  录像目录 : %s" % cfg.get("record_dir"))
    out("  磁盘剩余 : %.1f GB" % free)

    try:
        n = recorder.purge_work_dir(cfg)
        if n:
            out("  已清理   : %d 个上次遗留的临时分片目录" % n)
            log("启动时清理了 %d 个遗留临时目录" % n)
    except Exception as e:
        log("清理临时目录失败：%s" % e, "debug")

    monitor = Monitor(cfg, log)
    server = ConsoleServer(cfg, monitor, log, port=args.port or 8765)
    try:
        url = server.start()
    except Exception as e:
        log("控制台启动失败：%s" % e, "error")
        fatal("控制台启动失败：\n%s\n\n请检查端口是否被占用。" % e)
        return 1

    out("  控制台   : %s" % url)
    out("\n  关闭方式：在控制台页面点「退出程序」，或直接结束本进程\n")
    log("控制台已就绪：%s" % url)

    if not args.no_browser:
        if not server.open_browser(url):
            msgbox("控制台已经启动，但没能自动打开浏览器。\n\n"
                   "请手动复制下面的地址到浏览器打开：\n\n%s" % url,
                   "请手动打开控制台", error=False)

    if not ok:
        # 放在浏览器打开之后弹，避免阻塞启动
        msgbox("没有找到 FFmpeg，录制功能无法使用。\n\n"
               "解决办法（任选其一）：\n"
               "1. 下载 ffmpeg.exe 放到本程序所在目录\n"
               "2. 安装 FFmpeg 并加入系统 PATH\n\n"
               "程序仍会启动，添加直播间和状态监控都正常，"
               "但无法真正录制。", "缺少 FFmpeg", error=False)

    if args.start or cfg.get("autostart"):
        monitor.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        out("\n正在退出…")
    finally:
        try:
            monitor.stop()
        except Exception:
            pass
        log("程序退出")
    return 0


def main():
    parser = argparse.ArgumentParser(description="直播哨兵 LiveSentinel")
    parser.add_argument("--start", action="store_true", help="启动后立即开始监控")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--port", type=int, default=0, help="控制台端口")
    parser.add_argument("--check", metavar="ADDR", help="只探测一个直播间后退出")
    args = parser.parse_args()
    try:
        return run(args)
    except SystemExit:
        raise
    except Exception as e:
        import traceback
        detail = traceback.format_exc()
        try:
            with open(os.path.join(config.DATA_DIR, "crash.log"), "a",
                      encoding="utf-8") as f:
                f.write("\n=== %s ===\n%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), detail))
        except Exception:
            pass
        fatal("程序遇到未处理的错误：\n\n%s\n\n详细信息已写入 data/crash.log" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
