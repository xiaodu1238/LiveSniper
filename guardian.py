# -*- coding: utf-8 -*-
"""LiveSentinel 守护脚本：服务消失或僵死时自动重新拉起。

设计要点：
  * 不杀 9361 渲染浏览器（登录态在它内存里）；
  * 用「8765 端口是否真在监听」判断服务是否活着，绝不能用「有没有
    pythonw 进程」——开机自启的常驻守护自己就是 pythonw，旧逻辑会死锁；
  * 探活走 /api/state（轻量 JSON）+ 8 秒超时，避免 CDP 探测忙时误判；
  * 连续多次不通但端口仍在监听才判定僵死并重启，避免打断正常录制。
"""
import os
import sys
import time
import subprocess
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(BASE, "data", "guardian.log")
PYW = os.path.join(BASE, "buildvenv", "Scripts", "pythonw.exe")
# 控制台版解释器：配 CREATE_NO_WINDOW 同样无窗口，但不受 Store 别名劫持影响
PYC = os.path.join(BASE, "buildvenv", "Scripts", "python.exe")
APP = os.path.join(BASE, "app.py")
PORT = 8765
URL = "http://127.0.0.1:%d/api/state" % PORT
SPAWN_COOLDOWN = 90          # 刚拉起后给服务留出启动时间
STUCK_LIMIT = 6              # 连续 6 次（约 3 分钟）才判定僵死
_last_spawn = 0.0
_stuck = 0


def log(msg):
    try:
        mode = "a"
        if os.path.isfile(LOG) and os.path.getsize(LOG) > 200000:
            mode = "w"
        with open(LOG, mode, encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def alive():
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(URL, timeout=8) as r:
            return r.status == 200
    except Exception:
        return False


def listener_pid():
    """返回监听 8765 的进程 PID，没有则 None。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True,
                             timeout=10).stdout.decode("gbk", "ignore")
        for line in out.splitlines():
            if (":%d" % PORT) in line and "LISTENING" in line.upper():
                try:
                    return int(line.split()[-1])
                except ValueError:
                    pass
    except Exception:
        pass
    return None


def spawn():
    """拉起服务；失败时依次换其他解释器重试，并验证端口真的起来了。

    本机 Windows「应用执行别名」会间歇把 buildvenv 的 pythonw.exe 劫持成
    Microsoft Store 的 pythonw3.13 stub，Popen 直接抛
    OSError(22, '找不到适用的应用许可证')。2026-11-11 09:07 就因这一次
    失败让服务空窗 2.5 小时、漏录上午直播。故增加 python.exe 兜底
    （CREATE_NO_WINDOW / DETACHED_PROCESS 下同样完全无窗口）。
    """
    global _last_spawn
    flags = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
    candidates = [PYW, PYC]
    exe_self = sys.executable or ""
    if exe_self and os.path.normcase(os.path.abspath(exe_self)) not in {
            os.path.normcase(os.path.abspath(x)) for x in candidates}:
        candidates.append(exe_self)      # 最后兜底：当前解释器本身
    for exe in candidates:
        if not os.path.isfile(exe):
            continue
        try:
            subprocess.Popen([exe, APP, "--start", "--no-browser"], cwd=BASE,
                             creationflags=flags, close_fds=True,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except Exception as e:
            log("拉起失败（%s）：%r，换下一个解释器"
                % (os.path.basename(exe), e))
            continue
        # 验证真的起来了：最多等 15 秒看 8765 是否开始监听
        for _ in range(15):
            if listener_pid() is not None:
                _last_spawn = time.time()
                log("已重新拉起服务（%s）" % os.path.basename(exe))
                return True
            time.sleep(1)
        log("进程已起但 8765 未监听（%s），下一轮继续重试"
            % os.path.basename(exe))
        return False                     # app.py 有文件锁，不重复拉起
    log("所有解释器均拉起失败")
    return False


def check_once():
    global _stuck, _last_spawn
    if alive():
        _stuck = 0
        return
    pid = listener_pid()
    if pid is not None:
        _stuck += 1
        if _stuck >= STUCK_LIMIT:
            log("连续 %d 次 HTTP 无响应，判定服务僵死，重启 PID %d" % (_stuck, pid))
            try:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10,
                               creationflags=0x08000000)
            except Exception as e:
                log("结束僵死进程失败：%r" % e)
            time.sleep(2)
            if listener_pid() is None:
                _stuck = 0
                _last_spawn = 0.0
                spawn()
        elif _stuck % 3 == 0:
            log("8765 在监听但 HTTP 暂未响应（%d/%d），继续观察"
                % (_stuck, STUCK_LIMIT))
        return
    _stuck = 0
    if time.time() - _last_spawn < SPAWN_COOLDOWN:
        log("刚拉起过服务，等待启动完成")
        return
    log("检测到服务停止（8765 无监听）")
    spawn()


def main():
    if "--loop" in sys.argv:
        log("守护常驻启动（每 30 秒探活一次）")
        while True:
            try:
                check_once()
            except Exception as e:
                log("守护异常：%r" % e)
            time.sleep(30)
    else:
        check_once()


if __name__ == "__main__":
    main()
