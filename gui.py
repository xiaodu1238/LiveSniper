"""直播哨兵 LiveSentinel —— 原生桌面界面（tkinter）。

替换原来的网页控制台：双击 exe 直接弹出一个真正的桌面窗口，
不再打开浏览器。录制内核仍复用 monitor / recorder / douyin。
"""
import os
import sys
import time
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog

import config
import douyin
import monitor as monitor_mod
from monitor import Logger, Monitor
import chat as chat_mod


# 无控制台（windowed exe）模式下 stdout/stderr 为 None，print 会崩
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


STATUS_COLOR = {
    "living": "#1a7f37", "recording": "#1a7f37",
    "checking": "#0969da", "waiting": "#6e7781",
    "disabled": "#6e7781", "idle": "#24292f",
    "error": "#cf222e", "queued": "#9a6700",
}
STATUS_CN = {
    "living": "直播中", "recording": "录制中", "checking": "探测中",
    "waiting": "等待时段", "disabled": "已禁用", "idle": "未开播",
    "error": "出错", "queued": "排队中",
}


class App:
    def __init__(self):
        self.cfg = config.load()
        self.log = Logger(config.LOG_PATH)
        self.monitor = Monitor(self.cfg, self.log)
        self.chat_watchers = {}     # web_rid -> ChatWatcher
        self.room_rows = {}         # room_id -> widgets
        self._closing = False

        self.root = tk.Tk()
        self.root.title("直播哨兵 LiveSentinel v%s" % config.VERSION)
        self.root.geometry("1000x660")
        self.root.minsize(820, 520)

        self._build_ui()

        # 退出时清理
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.monitor.start()
        self._refresh()
        self.root.mainloop()

    # ---------------------------------------------------------- UI 构建
    def _build_ui(self):
        # 顶部工具栏
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill=tk.X)

        ttk.Label(top, text="直播间链接 / 房间号 / 主页分享：",
                  font=("Microsoft YaHei", 10)).pack(anchor=tk.W)
        row = ttk.Frame(top)
        row.pack(fill=tk.X, pady=(4, 0))
        self.url_var = tk.StringVar()
        self.url_entry = ttk.Entry(row, textvariable=self.url_var, font=("Consolas", 11))
        self.url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4)
        self.url_entry.bind("<Return>", lambda e: self._add_room())
        ttk.Button(row, text="添加监控", command=self._add_room).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(row, text="设置", command=self._open_settings).pack(side=tk.LEFT, padx=(6, 0))
        self.monitor_btn = ttk.Button(row, text="暂停监控", command=self._toggle_monitor)
        self.monitor_btn.pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(row, text="退出", command=self._on_close).pack(side=tk.RIGHT)

        # 主体：左房间列表，右日志/弹幕
        body = ttk.Frame(self.root)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=(6, 0))

        # 左：房间列表
        left = ttk.LabelFrame(body, text="监控列表", padding=6)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.rooms_canvas = tk.Canvas(left, highlightthickness=0)
        self.rooms_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll = ttk.Scrollbar(left, orient=tk.VERTICAL,
                                command=self.rooms_canvas.yview)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.rooms_canvas.configure(yscrollcommand=yscroll.set)
        self.rooms_inner = ttk.Frame(self.rooms_canvas)
        self.rooms_canvas.create_window((0, 0), window=self.rooms_inner, anchor=tk.NW)
        self.rooms_inner.bind("<Configure>", lambda e: self.rooms_canvas.configure(
            scrollregion=self.rooms_canvas.bbox("all")))
        self.rooms_canvas.bind_all("<MouseWheel>", self._on_mousewheel)

        # 右：日志 + 弹幕
        right = ttk.Frame(body, width=360)
        right.pack(side=tk.RIGHT, fill=tk.BOTH, padx=(8, 0))
        right.pack_propagate(False)

        nb = ttk.Notebook(right)
        nb.pack(fill=tk.BOTH, expand=True)

        log_frame = ttk.Frame(nb)
        nb.add(log_frame, text="运行日志")
        self.log_text = scrolledtext.ScrolledText(
            log_frame, font=("Consolas", 9), bg="#0d1117", fg="#c9d1d9",
            state=tk.DISABLED, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)

        dm_frame = ttk.Frame(nb)
        nb.add(dm_frame, text="弹幕")
        self.dm_text = scrolledtext.ScrolledText(
            dm_frame, font=("Microsoft YaHei", 10), state=tk.DISABLED, wrap=tk.WORD)
        self.dm_text.pack(fill=tk.BOTH, expand=True)
        ttk.Button(dm_frame, text="清空弹幕",
                   command=lambda: self._clear_dm()).pack(anchor=tk.E, pady=4)

        # 底部状态栏
        self.status_var = tk.StringVar()
        self.status_var.set("正在初始化…")
        ttk.Label(self.root, textvariable=self.status_var, relief=tk.SUNKEN,
                  anchor=tk.W, padding=(8, 3)).pack(fill=tk.X, side=tk.BOTTOM)

    # ---------------------------------------------------------- 房间列表
    def _on_mousewheel(self, event):
        self.rooms_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _room_cfg(self, room_id):
        for r in self.cfg.get("rooms", []):
            if r["id"] == room_id:
                return r
        return {}

    def _create_row(self, r):
        rid = r["id"]
        frame = ttk.LabelFrame(self.rooms_inner, padding=6)
        frame.pack(fill=tk.X, pady=4, padx=2)

        head = ttk.Frame(frame)
        head.pack(fill=tk.X)
        name_lbl = ttk.Label(head, text="", font=("Microsoft YaHei", 11, "bold"))
        name_lbl.pack(side=tk.LEFT, anchor=tk.W)
        status_lbl = ttk.Label(head, text="", font=("Microsoft YaHei", 10, "bold"))
        status_lbl.pack(side=tk.RIGHT, anchor=tk.E)

        info_lbl = ttk.Label(frame, text="", foreground="#57606a",
                             font=("Microsoft YaHei", 9))
        info_lbl.pack(fill=tk.X, pady=(2, 4))

        ctrl = ttk.Frame(frame)
        ctrl.pack(fill=tk.X)

        quality_var = tk.StringVar(value=r.get("quality") or "AUTO")
        qc = ttk.Combobox(ctrl, textvariable=quality_var, width=10,
                          state="readonly",
                          values=["AUTO"] + list(config.QUALITY_ORDER))
        qc.pack(side=tk.LEFT)
        qc.bind("<<ComboboxSelected>>",
                lambda e, rid=rid, v=quality_var: self._set_quality(rid, v.get()))

        danmaku_var = tk.BooleanVar(value=bool(self._room_cfg(rid).get("danmaku")))
        dm = ttk.Checkbutton(ctrl, text="弹幕", variable=danmaku_var,
                             command=lambda rid=rid, v=danmaku_var: self._set_danmaku(rid, v.get()))
        dm.pack(side=tk.LEFT, padx=(8, 0))

        probe_btn = ttk.Button(ctrl, text="探测",
                               command=lambda rid=rid: self._probe(rid))
        probe_btn.pack(side=tk.LEFT, padx=(8, 0))

        rec_btn = ttk.Button(ctrl, text="录制")
        rec_btn.pack(side=tk.LEFT, padx=(6, 0))

        del_btn = ttk.Button(ctrl, text="删除",
                             command=lambda rid=rid: self._remove_room(rid))
        del_btn.pack(side=tk.RIGHT)

        self.room_rows[rid] = {
            "frame": frame, "name": name_lbl, "status": status_lbl,
            "info": info_lbl, "quality": quality_var, "danmaku": danmaku_var,
            "rec_btn": rec_btn,
        }
        self._update_row(r)

    def _update_row(self, r):
        rid = r["id"]
        row = self.room_rows.get(rid)
        if not row:
            self._create_row(r)
            return
        name = r.get("name") or r.get("web_rid") or "未命名"
        row["name"].config(text=name)
        st = r.get("status") or "idle"
        row["status"].config(text=STATUS_CN.get(st, st),
                             foreground=STATUS_COLOR.get(st, "#24292f"))
        info = r.get("info") or {}
        bits = []
        if info.get("author"):
            bits.append("主播：%s" % info["author"])
        if info.get("title"):
            bits.append("标题：%s" % info["title"])
        if info.get("user_count"):
            bits.append("在线：%s" % info["user_count"])
        if r.get("last_error"):
            bits.append("错误：%s" % r["last_error"])
        row["info"].config(text="   ".join(bits))

        recording = bool(r.get("recording"))
        btn = row["rec_btn"]
        if recording:
            btn.config(text="停止录制", command=lambda rid=rid: self._stop_rec(rid))
        else:
            btn.config(text="立即录制", command=lambda rid=rid: self._start_rec(rid))

    def _update_rooms(self, snap):
        ids = {r["id"] for r in snap["rooms"]}
        for rid in list(self.room_rows.keys()):
            if rid not in ids:
                self.room_rows[rid]["frame"].destroy()
                del self.room_rows[rid]
        for r in snap["rooms"]:
            if r["id"] in self.room_rows:
                self._update_row(r)
            else:
                self._create_row(r)

    # ---------------------------------------------------------- 弹幕管理
    def _manage_chat(self, snap):
        wanted = {}
        for r in snap["rooms"]:
            live = r.get("status") in ("living", "recording")
            if live and self._room_cfg(r["id"]).get("danmaku"):
                wanted[r["web_rid"]] = r["id"]
        # 停止不再需要的
        for web_rid, w in list(self.chat_watchers.items()):
            if web_rid not in wanted:
                w.stop()
                del self.chat_watchers[web_rid]
        # 启动新需要的
        for web_rid, room_id in wanted.items():
            if web_rid not in self.chat_watchers:
                w = chat_mod.ChatWatcher(
                    web_rid, self.cfg,
                    lambda label, text, wr=web_rid: self._on_danmaku(wr, label, text))
                self.chat_watchers[web_rid] = w
                w.start()

    def _on_danmaku(self, web_rid, label, text):
        def _append():
            if self._closing:
                return
            self.dm_text.config(state=tk.NORMAL)
            ts = time.strftime("%H:%M:%S")
            self.dm_text.insert(tk.END, "[%s] %s：%s\n" % (ts, label, text))
            self.dm_text.see(tk.END)
            # 限制行数
            lines = int(self.dm_text.index("end-1c").split(".")[0])
            if lines > 2000:
                self.dm_text.delete("1.0", "200.0")
            self.dm_text.config(state=tk.DISABLED)
        self.root.after(0, _append)

    def _clear_dm(self):
        self.dm_text.config(state=tk.NORMAL)
        self.dm_text.delete("1.0", tk.END)
        self.dm_text.config(state=tk.DISABLED)

    # ---------------------------------------------------------- 状态栏/日志
    def _update_statusbar(self, snap):
        txt = "监控：%s   活跃录制：%d   磁盘剩余：%.1f GB" % (
            ("运行中" if snap.get("running") else "已暂停"),
            snap.get("active", 0), snap.get("disk_free_gb", 0))
        if snap.get("paused"):
            txt = "监控：已暂停   " + txt
        self.status_var.set(txt)
        self.monitor_btn.config(text="开始监控" if snap.get("paused") else "暂停监控")

    def _update_log(self):
        lines = self.log.tail(200)
        self.log_text.config(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.insert(tk.END, "\n".join(lines))
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)

    # ---------------------------------------------------------- 主刷新循环
    def _refresh(self):
        if self._closing:
            return
        try:
            snap = self.monitor.snapshot()
        except Exception:
            snap = None
        if snap:
            self._update_statusbar(snap)
            self._update_rooms(snap)
            self._manage_chat(snap)
        self._update_log()
        self.root.after(1500, self._refresh)

    # ---------------------------------------------------------- 操作
    def _add_room(self):
        text = self.url_var.get().strip()
        if not text:
            messagebox.showwarning("提示", "请先粘贴直播间链接或房间号")
            return
        try:
            info = douyin.analyze_input(text, self.cfg)
        except Exception as e:
            messagebox.showerror("无法识别", str(e))
            return
        web_rid = info["rid"]
        name = info.get("nickname") or ""
        room = config.new_room(web_rid, name=name, url=info["url"])
        if info.get("sec_uid"):
            room["sec_uid"] = info["sec_uid"]
        if info.get("owner_id"):
            room["owner_id"] = info["owner_id"]
        self.cfg["rooms"].append(room)
        config.save(self.cfg)
        self.monitor._sync_state()
        self.url_var.set("")
        if info.get("warning"):
            messagebox.showinfo("已添加", info["warning"])
        self._refresh()

    def _probe(self, room_id):
        self.monitor.force_check(room_id)
        self._refresh()

    def _start_rec(self, room_id):
        ok, msg = self.monitor.manual_start(room_id)
        if not ok:
            messagebox.showinfo("提示", msg)
        self._refresh()

    def _stop_rec(self, room_id):
        self.monitor.manual_stop(room_id)
        self._refresh()

    def _remove_room(self, room_id):
        if not messagebox.askyesno("确认", "确定删除这个监控项？"):
            return
        self.cfg["rooms"] = [r for r in self.cfg["rooms"] if r["id"] != room_id]
        config.save(self.cfg)
        self.monitor._sync_state()
        # 关掉对应的弹幕
        rc = self._room_cfg(room_id)
        web_rid = rc.get("web_rid")
        if web_rid in self.chat_watchers:
            self.chat_watchers[web_rid].stop()
            del self.chat_watchers[web_rid]
        self._refresh()

    def _set_quality(self, room_id, quality):
        rc = self._room_cfg(room_id)
        if rc:
            rc["quality"] = quality
            config.save(self.cfg)

    def _set_danmaku(self, room_id, on):
        rc = self._room_cfg(room_id)
        if rc:
            rc["danmaku"] = bool(on)
            config.save(self.cfg)
        self._refresh()

    def _toggle_monitor(self):
        self.monitor.paused = not self.monitor.paused
        self._refresh()

    # ---------------------------------------------------------- 设置
    def _open_settings(self):
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.geometry("480x420")
        win.transient(self.root)
        win.grab_set()

        f = ttk.Frame(win, padding=12)
        f.pack(fill=tk.BOTH, expand=True)

        fields = []
        rows = [
            ("录像保存目录", "record_dir", True),
            ("FFmpeg 路径", "ffmpeg", False),
            ("轮询间隔(秒)", "interval", False),
            ("最大并发录制", "max_concurrent", False),
            ("默认清晰度", "quality", False),
        ]
        vars_ = {}
        for label, key, is_dir in rows:
            ttk.Label(f, text=label).pack(anchor=tk.W, pady=(6, 0))
            v = tk.StringVar(value=str(self.cfg.get(key, "")))
            vars_[key] = (v, is_dir)
            row = ttk.Frame(f)
            row.pack(fill=tk.X)
            ttk.Entry(row, textvariable=v).pack(side=tk.LEFT, fill=tk.X, expand=True)
            if is_dir:
                ttk.Button(row, text="浏览",
                           command=lambda v=v: v.set(filedialog.askdirectory()
                                                      or v.get())).pack(side=tk.LEFT, padx=4)

        ttk.Label(f, text="默认清晰度（可选：AUTO/FULL_HD1/HD1/SD1/SD2）").pack(
            anchor=tk.W, pady=(6, 0))

        # 复用本机浏览器登录态（绕过抖音风控）
        cb_var = tk.BooleanVar(value=bool(self.cfg.get("use_browser_cookies", True)))
        cb = ttk.Checkbutton(
            f, text="使用本机浏览器登录态（绕过抖音风控，需已在 Chrome/Edge 登录抖音）",
            variable=cb_var)
        cb.pack(anchor=tk.W, pady=(10, 0))

        # 一键登录抖音：弹出真实浏览器，扫码/手机确认后自动抓登录态
        login_frame = ttk.Frame(f)
        login_frame.pack(anchor=tk.W, pady=(8, 0), fill=tk.X)
        _ck = (self.cfg.get("douyin_cookies") or "")
        has_login = ("sessionid=" in _ck) or ("sid_tt=" in _ck)
        login_status = ttk.Label(
            login_frame,
            text="抖音登录态：%s" % ("已保存 ✓" if has_login
                                     else "未登录（必须点右侧「登录抖音」扫码）"))
        login_status.pack(side=tk.LEFT)
        login_btn = ttk.Button(login_frame, text="登录抖音",
                               command=lambda: self._do_login(login_status))
        login_btn.pack(side=tk.RIGHT, padx=4)

        def _save():
            for key, (v, is_dir) in vars_.items():
                val = v.get().strip()
                if key in ("interval", "max_concurrent"):
                    try:
                        val = int(val)
                    except Exception:
                        val = self.cfg.get(key)
                self.cfg[key] = val
            self.cfg["use_browser_cookies"] = cb_var.get()
            config.save(self.cfg)
            messagebox.showinfo("已保存", "设置已保存，部分项下次启动时完全生效", parent=win)
            win.destroy()

        ttk.Button(f, text="保存", command=_save).pack(pady=14)

    def _do_login(self, status_label):
        """后台弹出真实浏览器让用户登录抖音，登录成功后自动保存登录态。"""
        import threading
        status_label.config(text="请在弹出的浏览器中登录抖音（扫码/手机确认）…")
        status_label.update_idletasks()

        def _run():
            try:
                import cdp_browser
                cookies = cdp_browser.capture_login_cookies(timeout=240)
            except Exception as e:
                cookies = ""
                err = str(e)
            self.root.after(0, lambda: _finish(cookies))

        def _finish(cookies):
            if cookies:
                self.cfg["douyin_cookies"] = cookies
                config.save(self.cfg)
                status_label.config(text="抖音登录态：已保存 ✓")
                messagebox.showinfo(
                    "登录成功",
                    "抖音登录态已保存。现在可以直接添加直播间并正常探测/录制了。",
                    parent=self.root)
            else:
                status_label.config(text="登录态：未获取到（请重试或确认已登录）")
                messagebox.showwarning(
                    "未获取到登录态",
                    "没检测到登录成功。请确认在弹出的浏览器里用抖音 App 扫码/"
                    "手机号完成了登录，再点一次「登录抖音」。",
                    parent=self.root)

        threading.Thread(target=_run, daemon=True).start()

    # ---------------------------------------------------------- 退出
    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        for w in self.chat_watchers.values():
            w.stop()
        self.chat_watchers.clear()
        try:
            self.monitor.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass


def main():
    App()


if __name__ == "__main__":
    main()
