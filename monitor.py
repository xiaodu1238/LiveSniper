"""监控引擎：轮询房间状态、按时间窗调度、拉起与守护录制会话。"""
import collections
import json
import os
import random
import threading
import time

import config
import douyin
import recorder
from notify import Notifier


class Logger:
    """内存环形缓冲 + 文件落盘的结构化日志。"""

    LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}

    def __init__(self, path: str, level: str = "info"):
        self.path = path
        self.level = self.LEVELS.get(level, 20)
        self.buf = collections.deque(maxlen=600)
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def __call__(self, msg: str, level: str = "info"):
        if self.LEVELS.get(level, 20) < self.level:
            return
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        line = "[%s] %-5s %s" % (ts, level.upper(), msg)
        with self._lock:
            self.buf.append(line)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    def tail(self, n: int = 200):
        with self._lock:
            return list(self.buf)[-n:]


class Monitor:
    """后台监控线程。"""

    def __init__(self, cfg: dict, log: Logger = None):
        self.cfg = cfg
        self.log = log or Logger(config.LOG_PATH)
        self.notifier = Notifier(cfg, self.log)
        self._thread = None
        self._running = False
        self._lock = threading.RLock()
        self.state = {}          # room_id -> 运行时状态
        self.records = []        # 录像历史
        self.started_at = None
        self.paused = False
        self._load_records()
        self._sync_state()

    # ------------------------------------------------------------ 状态
    def _blank_state(self):
        return {
            "status": "idle",        # idle/checking/living/recording/waiting/disabled/error/queued
            "status_text": "待机",
            "last_check": 0,
            "next_check": 0,
            "info": None,
            "session": None,
            "errors": 0,
            "last_error": "",
            "retry_at": 0,
            "live_since": 0,
            "last_record_at": 0,
            "total_seconds": 0,
        }

    def _sync_state(self):
        with self._lock:
            ids = {r["id"] for r in self.cfg.get("rooms", [])}
            for rid in list(self.state.keys()):
                if rid not in ids:
                    st = self.state.pop(rid)
                    if st.get("session"):
                        try:
                            st["session"].stop()
                        except Exception:
                            pass

    def room_state(self, room_id):
        with self._lock:
            return self.state.get(room_id) or self._blank_state()

    # ------------------------------------------------------------ 历史
    def _records_path(self):
        return os.path.join(config.DATA_DIR, "records.json")

    def _load_records(self):
        try:
            with open(self._records_path(), "r", encoding="utf-8") as f:
                self.records = json.load(f)[-500:]
        except Exception:
            self.records = []

    def _save_records(self):
        try:
            tmp = self._records_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.records[-500:], f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._records_path())
        except Exception:
            pass

    def _add_record(self, rec: dict):
        with self._lock:
            self.records.append(rec)
            self.records = self.records[-500:]
            self._save_records()

    # ------------------------------------------------------------ 生命周期
    def start(self):
        if self._running:
            return
        self._running = True
        self.started_at = time.time()
        # 启动时错峰：所有房间同一瞬间探测会形成请求突发，触发平台风控
        import random as _rand
        interval = int(self.cfg.get("interval") or 60)
        now = time.time()
        with self._lock:
            for i, room in enumerate(self.cfg.get("rooms", [])):
                st = self.state.setdefault(room["id"], self._blank_state())
                if not st.get("session"):
                    st["next_check"] = (now + i * max(interval // 2, 15)
                                        + _rand.uniform(5, 20))
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="monitor")
        self._thread.start()
        self.log("监控引擎已启动（房间已错峰调度）")

    def stop(self):
        self._running = False
        self.log("监控引擎已停止")
        with self._lock:
            for st in self.state.values():
                if st.get("session"):
                    st["session"].stop()
                    st["session"].finalize()
                    st["session"] = None

    @property
    def running(self):
        return self._running

    # ------------------------------------------------------------ 主循环
    def _loop(self):
        while self._running:
            try:
                self._tick()
            except Exception as e:
                self.log("监控循环异常：%s" % e, "error")
            time.sleep(1.5)

    def _tick(self):
        if self.paused:
            time.sleep(1)
            return
        now = time.time()
        rooms = list(self.cfg.get("rooms", []))
        with self._lock:
            valid = {r["id"] for r in rooms}
        for rid in [k for k in self.state if k not in valid]:
            self.state.pop(rid, None)

        for room in rooms:
            st = self.state.setdefault(room["id"], self._blank_state())
            if not room.get("enabled", True):
                self._stop_session(room, st, "已禁用", notify=False)
                st["status"] = "disabled"
                st["status_text"] = "已禁用"
                continue
            if not config.in_window(room.get("schedule")):
                self._stop_session(room, st, "超出监控时段")
                st["status"] = "waiting"
                st["status_text"] = "等待时段"
                continue

            if st["session"]:
                self._supervise(room, st)
                continue

            if st["retry_at"] and now < st["retry_at"]:
                st["status_text"] = "重连等待中"
                continue
            if now < st["next_check"]:
                continue
            self._check(room, st)

    # ------------------------------------------------------------ 探测
    def _effective_interval(self) -> float:
        """开播高峰时段用加密间隔，其余时间用常规间隔（省请求量防风控）。"""
        base = float(self.cfg.get("interval") or 150)
        windows = self.cfg.get("burst_windows") or []
        if not windows:
            return base
        bi = float(self.cfg.get("burst_interval") or 30)
        try:
            now = time.strftime("%H:%M")
            for w in windows:
                if isinstance(w, (list, tuple)) and len(w) == 2 \
                        and w[0] <= now <= w[1]:
                    return bi
        except Exception:
            pass
        return base

    def _check(self, room: dict, st: dict, manual: bool = False):
        st["last_check"] = time.time()
        st["status"] = "checking"
        st["status_text"] = "探测中"
        interval = self._effective_interval()
        jitter = float(self.cfg.get("jitter") or 0.3)
        try:
            kind, rid, url = douyin.parse_room_input(room.get("url") or room.get("web_rid"),
                                                     self.cfg)
            info = douyin.fetch_room(rid, self.cfg, kind)
        except Exception as e:
            import traceback
            st["errors"] += 1
            st["last_error"] = str(e)
            st["status"] = "error"
            st["status_text"] = "探测失败"
            backoff = min(interval * (2 ** min(st["errors"], 4)), 300)
            s = str(e)
            if "验证码" in s or "风控" in s:
                # 风控期间高频重试只会延长封锁，一律拉长退避
                backoff = max(backoff, 900)
            elif any(k in s for k in ("10051", "10053", "timed out",
                                      "urlopen error", "无法连接", "网络不可")):
                # 本机网络闪断：网络一恢复要尽快重探，别等 5 分钟漏掉开播
                backoff = min(backoff, 30)
            st["next_check"] = time.time() + backoff
            self.log("房间 %s 探测失败：%s（%d 秒后重试）\n%s"
                     % (room.get("name"), e, int(backoff),
                        traceback.format_exc()), "warn")
            return

        st["errors"] = 0
        st["last_error"] = ""
        st["info"] = {
            "title": info.get("title"),
            "author": info.get("author"),
            "avatar": info.get("avatar"),
            "user_count": info.get("user_count"),
            "status_text": info.get("status_text"),
            "live": info.get("live"),
        }
        # 回填展示用的标题与主播
        if info.get("author"):
            room["last_author"] = info["author"]
        if info.get("title"):
            room["last_title"] = info["title"]

        # 主播身份绑定：首次探测时记下 sec_uid，之后每次核对。
        # 房间号理论上跟着主播走，但万一被平台回收给了别人，
        # 这里能第一时间发现，避免录到别人的直播。
        if not self._bind_identity(room, info, st):
            return

        if info.get("live"):
            st["status"] = "living"
            st["status_text"] = "直播中"
            if not st["live_since"]:
                st["live_since"] = time.time()
                self._on_live_start(room, info)
            self._start_session(room, st, info)
        else:
            st["status"] = "idle"
            st["status_text"] = "未开播"
            st["live_since"] = 0
            st["next_check"] = time.time() + interval * (1 + random.random() * jitter)

    def _bind_identity(self, room, info, st) -> bool:
        """绑定 / 核对主播身份。返回 False 表示身份冲突，本次探测结果应丢弃。"""
        sec = (info.get("sec_uid") or "").strip()
        owner_id = str(info.get("owner_id") or "").strip()
        nickname = (info.get("author") or "").strip()
        if not sec and not owner_id:
            return True          # 页面没给出身份信息（例如未开播），跳过校验

        known_sec = (room.get("sec_uid") or "").strip()
        known_uid = str(room.get("owner_id") or "").strip()

        if not known_sec and not known_uid:
            room["sec_uid"] = sec
            room["owner_id"] = owner_id
            if nickname:
                room["nickname"] = nickname
                # 用户没起名字时，用主播名补齐显示名
                if room.get("name") in (None, "", room.get("web_rid")):
                    room["name"] = nickname
            config.save(self.cfg)
            self.log("已绑定主播身份：%s（%s）" % (nickname or "未知", sec[:24]))
            return True

        mismatch = (
            (sec and known_sec and sec != known_sec)
            or (owner_id and known_uid and owner_id != known_uid)
        )
        if not mismatch:
            return True

        who_now = nickname or "未知主播"
        who_was = room.get("nickname") or room.get("name") or "原主播"
        st["status"] = "error"
        st["status_text"] = "房间号已换人"
        st["last_error"] = "该房间号现在指向「%s」，不再是「%s」" % (who_now, who_was)
        # 立刻停录，避免把别人的直播录进去
        self._stop_session(room, st, "房间号已换人", notify=False)
        st["next_check"] = time.time() + 1800
        self.log("⚠ 房间号 %s 已换人：%s → %s，已停止监控"
                 % (room.get("web_rid"), who_was, who_now), "warn")
        self.notifier.notify(
            "identity_changed", "【房间号已换人】",
            "房间号 %s 现在指向「%s」，而你要监控的是「%s」。\n"
            "已自动停止该房间的监控，请重新获取正确的直播间地址。"
            % (room.get("web_rid"), who_now, who_was),
            room_key=room["id"], dedupe=3600)
        return False

    def _on_live_start(self, room, info):
        self.log("检测到开播：%s - %s" % (info.get("author"), info.get("title")))
        quality = room.get("quality") or self.cfg.get("quality") or "AUTO"
        qkey, _ = douyin.pick_stream(info.get("streams") or {}, quality)
        self.notifier.notify(
            "live_start",
            "【开播】%s" % (info.get("author") or room.get("name")),
            "标题：%s\n清晰度：%s\n在线：%s"
            % (info.get("title") or "-",
               config.QUALITY_LABEL.get(qkey, qkey or "-"),
               info.get("user_count") or "-"),
            link="https://live.douyin.com/%s" % room.get("web_rid", ""),
            room_key=room["id"],
        )

    # ------------------------------------------------------------ 录制
    def _running_count(self):
        return sum(1 for st in self.state.values() if st.get("session"))

    def _purge_orphans(self, exclude_sid=""):
        """开录/重连前清掉上一次「暂停/停止」遗留的孤儿拉流进程。

        抖音 CDN 对同一路流只允许一个拉流端。孤儿 ffmpeg 不退，新开的
        ffmpeg 就会被拒绝并秒退（rc=1 / 0 字节 / 空 stderr），控制台表现为
        「断流重连中」，而老进程其实还在正常写分片。
        """
        active = set()
        for st in self.state.values():
            s = st.get("session")
            if s and s.session_id != exclude_sid:
                active.add(s.session_id)
        killed = recorder.kill_orphan_ffmpeg(self.cfg, active)
        if killed:
            self.log("开录前清理遗留拉流进程：%s" % killed, "warn")
        return killed

    def _start_session(self, room, st, info):
        # 已有会话时绝不再开第二个 ffmpeg。探测回调可能在录制过程中被触发
        # （例如 live_since 被清零、控制台手动检测），重复开录会造成：
        # 多路 ffmpeg 抢同一路流、新会话 0 字节秒退、控制台「断流重连中」
        # 假警报，而老 ffmpeg 其实还在正常写分片。
        if st.get("session") is not None:
            return
        # 先确保没有任何遗留进程占着这路流，再开新会话
        self._purge_orphans()
        ok, free = recorder.check_disk(self.cfg)
        if not ok:
            st["status_text"] = "磁盘空间不足"
            st["next_check"] = time.time() + 60
            self.notifier.notify("disk_low", "磁盘空间不足",
                                 "剩余 %.1f GB，已低于阈值，暂停新录制。" % free,
                                 room_key="__disk__", dedupe=1800)
            return
        limit = int(self.cfg.get("max_concurrent") or 3)
        if self._running_count() >= limit:
            st["status_text"] = "并发已满，排队中"
            st["next_check"] = time.time() + 15
            return

        quality = room.get("quality") or self.cfg.get("quality") or "AUTO"
        qkey, url = douyin.pick_stream(info.get("streams") or {}, quality)
        if not url:
            st["status_text"] = "未取到可用流"
            st["next_check"] = time.time() + 15
            return

        session = recorder.RecordingSession(room, url, qkey, self.cfg, qkey)
        if not session.start():
            st["status"] = "error"
            st["status_text"] = "启动录制失败"
            st["last_error"] = session.error
            st["next_check"] = time.time() + 30
            self.log("启动录制失败：%s" % session.error, "error")
            self.notifier.notify("record_failed", "录制启动失败",
                                 "%s\n原因：%s" % (room.get("name"), session.error),
                                 room_key=room["id"])
            return

        st["session"] = session
        st["status"] = "recording"
        st["status_text"] = "录制中"
        self.log("开始录制：%s [%s]" % (session.title, qkey))
        self.notifier.notify(
            "record_start",
            "【开始录制】%s" % session.author,
            "标题：%s\n清晰度：%s" % (session.title,
                                     config.QUALITY_LABEL.get(qkey, qkey)),
            link="https://live.douyin.com/%s" % room.get("web_rid", ""),
            room_key=room["id"],
        )

    def _supervise(self, room, st):
        session = st["session"]
        result = session.poll()
        if result == "recording":
            return

        # 先判断房间是不是已经下播了
        info = None
        try:
            kind, rid, _ = douyin.parse_room_input(room.get("url") or room.get("web_rid"),
                                                   self.cfg)
            info = douyin.fetch_room(rid, self.cfg, kind)
        except Exception as e:
            import traceback
            self.log("重连前状态探测失败：%s\n%s" % (e, traceback.format_exc()),
                     "warn")

        if info is not None and not info.get("live"):
            self._finish_session(room, st, "主播已下播", notify=True)
            return

        max_retries = int(self.cfg.get("max_retries") or 8)
        session.retries += 1
        if session.retries > max_retries:
            self._finish_session(room, st, "重连次数超限", notify=True, failed=True)
            return

        delay = min(5 * (2 ** (session.retries - 1)), 160)
        new_url = None
        if info and info.get("streams"):
            quality = room.get("quality") or self.cfg.get("quality") or "AUTO"
            _, new_url = douyin.pick_stream(info["streams"], quality)

        self.log("录制中断（%s），%d 秒后进行第 %d 次重连"
                 % ("进程退出" if result == "exited" else "数据停滞",
                    delay, session.retries), "warn")
        self.notifier.notify(
            "reconnect", "【断流重连】%s" % session.author,
            "已录 %s，第 %d 次重连，%d 秒后重试。"
            % (config.human_duration(session.elapsed()), session.retries, delay),
            room_key=room["id"], dedupe=0)

        st["status_text"] = "断流重连中"
        time.sleep(min(delay, 10))   # 分段等待，避免阻塞太久
        if delay > 10:
            self._sleep_interruptible(delay - 10)
        if not self._running:
            return
        # 重连前也清一次：stop() 万一没杀干净，旧进程仍占着这路流，
        # 新 ffmpeg 会立刻被 CDN 拒绝（秒退 / 0 字节）
        self._purge_orphans(session.session_id)
        session.restart(new_url)
        st["status"] = "recording"
        st["status_text"] = "录制中"
        _ = delay

    def _sleep_interruptible(self, seconds):
        end = time.time() + seconds
        while self._running and time.time() < end:
            time.sleep(1)

    def _finish_session(self, room, st, reason, notify=True, failed=False):
        session = st.get("session")
        if not session:
            return
        st["session"] = None
        st["live_since"] = 0
        rec = session.finalize()
        rec["reason"] = reason
        st["last_record_at"] = time.time()
        st["total_seconds"] += rec.get("duration") or 0
        self._add_record(rec)

        if rec["status"] == "done" and rec.get("path"):
            self.log("录制完成：%s（%s，%s）"
                     % (os.path.basename(rec["path"]),
                        config.human_duration(rec["duration"]),
                        config.human_size(rec["size"])))
            if notify:
                self.notifier.notify(
                    "record_done" if not failed else "record_failed",
                    "【录制完成】%s" % rec["author"],
                    "标题：%s\n时长：%s\n大小：%s\n分段：%d 段\n文件：%s"
                    % (rec["title"], config.human_duration(rec["duration"]),
                       config.human_size(rec["size"]), rec["retries"] + 1,
                       rec["path"]),
                    room_key=room["id"], dedupe=0)
        else:
            self.log("录制失败：%s（%s）" % (rec["title"], rec.get("error") or reason),
                     "error")
            if notify:
                self.notifier.notify(
                    "record_failed", "【录制失败】%s" % (rec["author"] or room.get("name")),
                    "标题：%s\n原因：%s\n已录时长：%s"
                    % (rec["title"], rec.get("error") or reason,
                       config.human_duration(rec.get("duration"))),
                    room_key=room["id"], dedupe=0)

        st["status"] = "idle"
        st["status_text"] = rec.get("reason") or "待机"
        st["next_check"] = time.time() + float(self.cfg.get("interval") or 30)

    def _stop_session(self, room, st, reason, notify=False):
        if st.get("session"):
            self._finish_session(room, st, reason, notify=notify)

    # ------------------------------------------------------------ 手动操作
    def force_check(self, room_id: str):
        room = self._find_room(room_id)
        if not room:
            return False, "房间不存在"
        st = self.state.setdefault(room["id"], self._blank_state())
        st["retry_at"] = 0
        threading.Thread(target=self._check, args=(room, st, True), daemon=True).start()
        return True, "已触发探测"

    def manual_start(self, room_id: str):
        room = self._find_room(room_id)
        if not room:
            return False, "房间不存在"
        st = self.state.setdefault(room["id"], self._blank_state())
        if st.get("session"):
            return False, "该房间正在录制"
        try:
            kind, rid, _ = douyin.parse_room_input(room.get("url") or room.get("web_rid"),
                                                   self.cfg)
            info = douyin.fetch_room(rid, self.cfg, kind)
        except Exception as e:
            return False, "探测失败：%s" % e
        st["info"] = {"title": info.get("title"), "author": info.get("author"),
                      "live": info.get("live"), "status_text": info.get("status_text"),
                      "avatar": info.get("avatar"), "user_count": info.get("user_count")}
        if not info.get("live"):
            return False, "该直播间当前未开播"
        self._start_session(room, st, info)
        return (st.get("session") is not None), st.get("status_text")

    def manual_stop(self, room_id: str):
        room = self._find_room(room_id)
        if not room:
            return False, "房间不存在"
        st = self.state.setdefault(room["id"], self._blank_state())
        if not st.get("session"):
            return False, "该房间未在录制"
        self._finish_session(room, st, "手动停止")
        return True, "已停止并保存"

    def _find_room(self, room_id):
        for r in self.cfg.get("rooms", []):
            if r["id"] == room_id:
                return r
        return None

    # ------------------------------------------------------------ 快照
    def snapshot(self):
        with self._lock:
            rooms = []
            for room in self.cfg.get("rooms", []):
                st = self.state.get(room["id"]) or self._blank_state()
                session = st.get("session")
                rooms.append({
                    "id": room["id"],
                    "name": room.get("name"),
                    "web_rid": room.get("web_rid"),
                    "url": room.get("url"),
                    "enabled": room.get("enabled", True),
                    "quality": room.get("quality") or "",
                    "note": room.get("note") or "",
                    "schedule": room.get("schedule") or {},
                    "nickname": room.get("nickname") or "",
                    "bound": bool(room.get("sec_uid") or room.get("owner_id")),
                    "status": st["status"],
                    "status_text": st["status_text"],
                    "info": st["info"],
                    "last_check": st["last_check"],
                    "last_error": st["last_error"],
                    "live_since": st["live_since"],
                    "total_seconds": st["total_seconds"],
                    "recording": session.snapshot() if session else None,
                })
            free = config.free_gb(self.cfg.get("record_dir") or "")
            return {
                "running": self._running,
                "paused": self.paused,
                "started_at": (time.strftime("%Y-%m-%d %H:%M:%S",
                                             time.localtime(self.started_at))
                               if self.started_at else ""),
                "rooms": rooms,
                "records": self.records[-60:][::-1],
                "disk_free_gb": round(free, 1),
                "active": self._running_count(),
                "today_seconds": sum(
                    r.get("duration") or 0 for r in self.records
                    if (r.get("started_at") or "")[:10] == time.strftime("%Y-%m-%d")),
            }
