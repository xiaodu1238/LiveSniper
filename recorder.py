"""录制引擎：用 FFmpeg 把直播流无损落盘为 TS 分片，结束后合并成单文件。

设计要点：
- 全程 -c copy，不重编码，CPU 占用极低。
- 先写 TS 分片再合并。TS 是流式封装，不存在索引写在文件尾的问题，
  因此进程被强杀也不会产生打不开的废文件。
- 断流判定用双判据：进程退出，或输出文件连续 N 秒无增长。
"""
import os
import re
import shutil
import subprocess
import time
import uuid

import config

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _ffdebug(msg: str):
    """把 FFmpeg 启动/退出细节写进独立文件，便于排查录不到数据的问题。"""
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "data", "ffmpeg_debug.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


# FFmpeg 会读取 http_proxy / https_proxy 环境变量。若本机代理软件（Clash 等）
# 挂掉或节点失效，而这两个变量还指向它，FFmpeg 就会去连一个坏代理，
# 表现为 "Connection to tcp://127.0.0.1:7897 failed: Error number -138"
# → 拉不到流 → 无限「断流重连」。所以调 FFmpeg 时必须剥掉这些变量。
_PROXY_ENV_KEYS = ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy",
                   "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY")


def ffmpeg_env() -> dict:
    """返回一份剔除了代理环境变量的环境副本，专供 FFmpeg 子进程使用。"""
    env = dict(os.environ)
    for k in _PROXY_ENV_KEYS:
        env.pop(k, None)
    return env


def resolve_ffmpeg(cfg: dict) -> str:
    """解析 FFmpeg 路径：显式配置 > 程序目录下的自带版本 > PATH。

    返回绝对路径，避免服务进程（pythonw / WindowsApps 启动器）的 PATH 与
    交互式环境不一致时，子进程 ffmpeg 解析到别的可执行文件或直接失败。
    """
    p = (cfg.get("ffmpeg") or "").strip()
    if p and p != "ffmpeg":
        return p
    local = os.path.join(config.BASE_DIR,
                         "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if os.path.exists(local):
        return local
    return shutil.which("ffmpeg") or "ffmpeg"


# ------------------------------------------------------------ 孤儿进程清理
def _work_root(cfg: dict) -> str:
    return os.path.join(cfg.get("record_dir") or
                        os.path.join(config.BASE_DIR, "recordings"), ".work")


def _mark_pid_done(path: str):
    """pid 文件改名作废，不做删除（本机安全软件会拦 D:/切片素材 下的删除）。"""
    try:
        os.rename(path, path + ".done")
    except OSError:
        pass


def orphan_ffmpeg(cfg: dict, keep_ids=()) -> list:
    """列出仍在运行的、已不属于任何活跃会话的孤儿 ffmpeg。

    每个会话启动时在 work_dir 写 ffmpeg.pid，这里只按记录的 PID 查存活，
    不依赖 PowerShell / wmic（本机安全策略会拦），也不会误杀用户自己开的
    ffmpeg。返回 [(pid, session_id), ...]。
    """
    root = _work_root(cfg)
    keep = {str(x) for x in keep_ids}
    try:
        names = os.listdir(root)
    except OSError:
        return []
    found = []
    for name in names:
        pf = os.path.join(root, name, "ffmpeg.pid")
        try:
            with open(pf, "r") as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            continue
        try:
            raw = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
                stdin=subprocess.DEVNULL, capture_output=True,
                timeout=6, creationflags=CREATE_NO_WINDOW).stdout or b""
            txt = (raw.decode("gbk", "ignore").lower()
                   if isinstance(raw, bytes) else raw)
        except Exception:
            continue
        if "ffmpeg" not in txt:
            _mark_pid_done(pf)       # 进程已退出，作废记录
            continue
        if name in keep:
            continue
        found.append((pid, name))
    return found


def kill_orphan_ffmpeg(cfg: dict, keep_ids=()) -> list:
    """开录前清掉孤儿 ffmpeg，返回实际杀掉的 [(pid, sid), ...]。"""
    killed = []
    root = _work_root(cfg)
    for pid, sid in orphan_ffmpeg(cfg, keep_ids):
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=8, creationflags=CREATE_NO_WINDOW)
            killed.append((pid, sid))
        except Exception:
            pass
        _mark_pid_done(os.path.join(root, sid, "ffmpeg.pid"))
    if killed:
        time.sleep(0.8)   # 等 CDN 连接与文件句柄释放
    return killed


# ------------------------------------------------------------ 合并时间戳修复
def _resolve_ffprobe(cfg: dict) -> str:
    ffmpeg = resolve_ffmpeg(cfg)
    d = os.path.dirname(ffmpeg)
    p = os.path.join(d, "ffprobe") if d else "ffprobe"
    if os.name == "nt" and not p.lower().endswith(".exe"):
        p += ".exe"
    return p


def _parts_pts_wrapped(parts, cfg) -> bool:
    """判断多分片是否存在 PTS 回绕（断流重连后新 ffmpeg 从 1.4 重新计时）。

    同一个 ffmpeg 连续切 segment 时起点递增（1.4 / 1800 / 3600 ...），
    二进制直拼是安全的；重连后新进程起点又回到 1.4，直拼会让播放器
    只认到最后一小段，表现为「后面没录上」。
    """
    if len(parts) < 2:
        return False
    ffprobe = _resolve_ffprobe(cfg)
    starts = []
    for p in parts:
        try:
            out = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=start_time",
                 "-of", "csv=p=0", p],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=20, creationflags=CREATE_NO_WINDOW)
            starts.append(float((out.stdout or "0").strip() or 0))
        except Exception:
            return False       # 探测不了就按老办法，不冒险改格式
    # 正常连续切段时起点按 segment_time 递增（1.4 / 1800 / 3600 ...）；
    # 只要后一段起点没有明显大于前一段，就说明中间换过 ffmpeg 进程。
    return any(starts[i] < starts[i - 1] + 10.0
               for i in range(1, len(starts)))


def _probe_duration_of(path, cfg) -> float:
    try:
        out = subprocess.run(
            [_resolve_ffprobe(cfg), "-v", "error",
             "-show_entries", "format=duration", "-of", "csv=p=0", path],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=30, creationflags=CREATE_NO_WINDOW)
        return float((out.stdout or "0").strip() or 0)
    except Exception:
        return 0.0


def _merge_parts_via_remux(parts, out_dir, stem, cfg) -> str:
    """PTS 回绕时：每个分片先单独归一化成 MP4，再用 concat demuxer 拼接。

    直接 concat TS 或字节直拼都会让 AAC/H264 时间戳错乱（边界之后无法
    解码）；先各自 remux 成 MP4 可把 AAC 转成标准 ASC 且时间轴从 0 开始。
    """
    import tempfile
    ffmpeg = resolve_ffmpeg(cfg)
    tmp = tempfile.mkdtemp(prefix="ls_merge_")
    try:
        mids = []
        for i, p in enumerate(parts):
            mid = os.path.join(tmp, "p%03d.mp4" % i)
            r = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", p,
                 "-c", "copy", "-avoid_negative_ts", "make_zero",
                 "-movflags", "+faststart", mid],
                stdin=subprocess.DEVNULL, capture_output=True,
                timeout=600, creationflags=CREATE_NO_WINDOW)
            if not os.path.isfile(mid) or os.path.getsize(mid) < 1024:
                raise RuntimeError("分片 %d 归一化未产出文件 rc=%d"
                                   % (i, r.returncode))
            # 末尾坏包会让 ffmpeg 返回非 0，但 MP4 往往已完整写出；
            # 用时长比对确认不是中途截断（截断的文件拼接后会丢内容）。
            if r.returncode != 0:
                d_src = _probe_duration_of(p, cfg)
                d_mid = _probe_duration_of(mid, cfg)
                if d_src <= 0 or d_mid < d_src - 2:
                    raise RuntimeError("分片 %d 归一化截断 rc=%d %.1f/%.1fs"
                                       % (i, r.returncode, d_mid, d_src))
            mids.append(mid)
        lst = os.path.join(tmp, "list.txt")
        with open(lst, "w", encoding="utf-8") as f:
            for m in mids:
                f.write("file '%s'\n" % m.replace("\\", "/"))
        target = os.path.join(out_dir, stem + ".mp4")
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "warning", "-y",
             "-f", "concat", "-safe", "0", "-i", lst,
             "-c", "copy", "-avoid_negative_ts", "make_zero",
             "-movflags", "+faststart", target],
            stdin=subprocess.DEVNULL, capture_output=True,
            timeout=900, creationflags=CREATE_NO_WINDOW)
        if not os.path.isfile(target) or os.path.getsize(target) < 1024:
            raise RuntimeError("拼接未产出文件 rc=%d" % r.returncode)
        expect = sum(_probe_duration_of(m, cfg) for m in mids)
        actual = _probe_duration_of(target, cfg)
        if r.returncode != 0 or (expect > 0 and actual < expect - 3):
            raise RuntimeError("拼接不完整 rc=%d %.1f/%.1fs"
                               % (r.returncode, actual, expect))
        return target
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def safe_name(name: str, fallback: str = "unnamed", limit: int = 60) -> str:
    name = _BAD_CHARS.sub("_", (name or "").strip())
    name = name.strip(" .")
    if not name:
        name = fallback
    return name[:limit]


class RecordingSession:
    """一次录制会话。"""

    def __init__(self, room: dict, stream_url: str, quality: str,
                 cfg: dict, stream_quality_key: str = ""):
        self.session_id = uuid.uuid4().hex[:10]
        self.room = room
        self.room_id = room.get("id")
        self.stream_url = stream_url
        self.quality = quality
        self.quality_key = stream_quality_key
        self.cfg = cfg
        self.segment_seconds = int(cfg.get("segment_seconds") or 1800)
        self.stall_timeout = int(cfg.get("stall_timeout") or 25)
        self.keep_parts = bool(cfg.get("keep_parts"))

        self.title = room.get("last_title") or room.get("name") or room.get("web_rid")
        self.author = room.get("last_author") or room.get("name") or "未知主播"
        self.started_at = time.time()
        self.ended_at = None
        self.retries = 0
        self.error = ""
        self.status = "starting"      # starting | recording | done | failed
        self.final_path = ""
        self.duration = 0
        self.file_size = 0

        root = cfg.get("record_dir") or os.path.join(config.BASE_DIR, "recordings")
        self.work_dir = os.path.join(root, ".work", self.session_id)
        self._proc = None
        self._last_size = 0
        self._last_grow = time.time()
        self._phase_start = time.time()   # 本轮拉流的起始时刻（重连后重置）
        self._stdin_ok = False

    # ------------------------------------------------------------ 内部
    def _ffmpeg_cmd(self):
        cfg = self.cfg
        ffmpeg = resolve_ffmpeg(cfg)
        ua = cfg.get("user_agent") or "Mozilla/5.0"
        pattern = os.path.join(self.work_dir, "part_%04d.ts")
        # 重连时接着已有的分片序号继续编号，避免覆盖上一段录像
        start_index = len(self.parts())
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "warning", "-y",
            "-user_agent", ua,
            "-headers", "Referer: https://live.douyin.com/\r\n",
            "-rw_timeout", "15000000",
            "-i", self.stream_url,
            "-c", "copy", "-map", "0",
            "-f", "segment",
            "-segment_time", str(self.segment_seconds),
            "-segment_format", "mpegts",
            "-segment_start_number", str(start_index),
            "-segment_list", os.path.join(self.work_dir, "index.csv"),
            "-segment_list_type", "csv",
            pattern,
        ]
        return cmd

    def parts(self):
        if not os.path.isdir(self.work_dir):
            return []
        names = [n for n in os.listdir(self.work_dir)
                 if n.startswith("part_") and n.endswith(".ts")]
        names.sort()
        return [os.path.join(self.work_dir, n) for n in names]

    def current_size(self) -> int:
        total = 0
        for p in self.parts():
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
        return total

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        os.makedirs(self.work_dir, exist_ok=True)
        cwd = os.path.dirname(os.path.abspath(resolve_ffmpeg(self.cfg)))
        cmd = self._ffmpeg_cmd()
        _ffdebug("START sid=%s cwd=%s cmd=%s"
                 % (self.session_id, cwd,
                    " ".join(str(x) for x in cmd)[:1600]))
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                cwd=cwd or None,
                creationflags=CREATE_NO_WINDOW,
                env=ffmpeg_env(),          # 剥掉 http_proxy，避免被坏代理拖死
            )
            self._stdin_ok = True
            # 记下 ffmpeg PID：会话被暂停/停止后万一进程没死透，下次开录前
            # 可据此精确清掉孤儿，避免它占着这路流让新进程秒退。
            try:
                with open(os.path.join(self.work_dir, "ffmpeg.pid"), "w") as f:
                    f.write(str(self._proc.pid))
            except OSError:
                pass
        except FileNotFoundError:
            self.error = "找不到 FFmpeg，请检查配置里的路径"
            self.status = "failed"
            return False
        except Exception as e:
            self.error = "启动 FFmpeg 失败：%s" % e
            self.status = "failed"
            return False

        self.status = "recording"
        self._last_size = 0
        self._last_grow = time.time()
        self._phase_start = time.time()
        return True

    def restart(self, new_url: str = None) -> bool:
        """断流后重启拉流。保持同一会话与同一分片目录，最终合并成一个文件。"""
        self.stop()
        if new_url:
            self.stream_url = new_url
        if self.status not in ("done", "failed"):
            self.status = "recording"
        return self.start()

    def poll(self) -> str:
        """返回 recording / stalled / exited。"""
        if self._proc is None:
            return "exited"
        rc = self._proc.poll()
        now = time.time()
        size = self.current_size()
        if size > self._last_size:
            self._last_size = size
            self._last_grow = now
        if rc is not None:
            return "exited"
        # 每一轮拉流启动后给 20 秒宽限期，避免刚连上就误判停滞
        if now - self._phase_start < 20:
            return "recording"
        if now - self._last_grow > self.stall_timeout:
            return "stalled"
        return "recording"

    def elapsed(self) -> int:
        end = self.ended_at or time.time()
        return int(end - self.started_at)

    def stop(self, timeout: int = 8):
        """优雅停止：先让 ffmpeg 自己收尾，超时再强制结束。"""
        self.ended_at = time.time()
        if self._proc is None:
            return
        if self._proc.poll() is None:
            if self._stdin_ok:
                try:
                    self._proc.stdin.write(b"q")
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=timeout)
                except Exception:
                    pass
            if self._proc.poll() is None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=6)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
        # 取回 stderr 方便排查
        try:
            err = (self._proc.stderr.read() or b"").decode("utf-8", "ignore")
            _ffdebug("STOP sid=%s rc=%s size=%d err=%s"
                     % (self.session_id, self._proc.returncode,
                        self.current_size(), err[-1200:].replace("\n", " | ")))
            if err.strip() and self.status != "done":
                self.error = err.strip().splitlines()[-1][:200]
        except Exception:
            pass
        for stream in (self._proc.stdin, self._proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        self._proc = None
        self.file_size = self.current_size()

    # ------------------------------------------------------------ 收尾
    def finalize(self) -> dict:
        """停止拉流、合并分片、移动到归档目录、返回录像记录。

        必须先把 ffmpeg 真正停掉再动分片：以前这里直接合并，ffmpeg 会变成
        孤儿继续拉流，等下一次「暂停/停止 → 继续录制」时，新 ffmpeg 去拉
        同一路流会被 CDN 判为重复连接而秒退（rc=1 / 0 字节），这就是
        「一暂停就坏」的根因。
        """
        self.stop()
        parts = self.parts()
        if not parts:
            self.status = "failed"
            self.error = self.error or "未产生任何录像数据"
            return self.record()

        root = self.cfg.get("record_dir") or os.path.join(config.BASE_DIR, "recordings")
        day = time.strftime("%Y-%m-%d", time.localtime(self.started_at))
        hhmmss = time.strftime("%H%M%S", time.localtime(self.started_at))
        out_dir = os.path.join(root, safe_name(self.author, "未知主播"), day)
        os.makedirs(out_dir, exist_ok=True)

        stem = "%s_%s" % (hhmmss, safe_name(self.title, "直播录像"))
        if len(parts) > 1:
            stem += "_共%d段" % len(parts)
        # 断流重连会让新分片的 PTS 回到 1.4，二进制直拼会造成时间轴回绕
        # （播放器/ASR 只认到最后一小段，看上去像「后面没录上」）。
        # 这种情况下改走「各段归一化 + concat」输出 MP4；探测不了或修复
        # 失败则回退到原来的直拼，绝不丢素材。
        wrapped = _parts_pts_wrapped(parts, self.cfg)
        target = os.path.join(out_dir, stem + (".mp4" if wrapped else ".ts"))

        try:
            if wrapped:
                try:
                    target = _merge_parts_via_remux(parts, out_dir, stem, self.cfg)
                except Exception as e:
                    self.error = "时间戳修复失败，已回退直拼（需手工修复）：%s" % e
                    target = os.path.join(out_dir, stem + ".ts")
                    with open(target, "wb") as out:
                        for p in parts:
                            with open(p, "rb") as src:
                                shutil.copyfileobj(src, out, 1024 * 1024)
            elif len(parts) == 1:
                # 优先同卷改名（不触发删除操作——本机安全软件会拦截删除，
                # shutil.move 的"复制+删源"路径曾被 [safe-delete] 守卫打断）
                try:
                    os.rename(parts[0], target)
                except OSError:
                    with open(target, "wb") as out:
                        with open(parts[0], "rb") as src:
                            shutil.copyfileobj(src, out, 1024 * 1024)
            else:
                with open(target, "wb") as out:
                    for p in parts:
                        with open(p, "rb") as src:
                            shutil.copyfileobj(src, out, 1024 * 1024)
            self.final_path = target
            self.file_size = os.path.getsize(target)
            self.duration = self._probe_duration(target) or self.elapsed()
            self.status = "done"
        except Exception as e:
            self.status = "failed"
            self.error = "合并失败：%s" % e
            self.final_path = ""
            return self.record()

        self._cleanup(parts)
        return self.record()

    def _cleanup(self, parts):
        if self.keep_parts:
            keep = os.path.join(os.path.dirname(self.final_path), ".parts",
                                os.path.basename(self.final_path) + ".parts")
            try:
                os.makedirs(keep, exist_ok=True)
                for p in parts:
                    shutil.move(p, os.path.join(keep, os.path.basename(p)))
            except Exception:
                pass
        _safe_rmtree(self.work_dir)

    def _probe_duration(self, path: str) -> int:
        ffmpeg = resolve_ffmpeg(self.cfg)
        ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe") if os.path.dirname(ffmpeg) else "ffprobe"
        if os.name == "nt" and not ffprobe.lower().endswith(".exe"):
            ffprobe += ".exe"
        try:
            out = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", path],
                stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=30, creationflags=CREATE_NO_WINDOW,
            )
            return int(float((out.stdout or "0").strip() or 0))
        except Exception:
            # ffprobe 不可用时按分片数估算
            return self.elapsed()

    def record(self) -> dict:
        return {
            "session_id": self.session_id,
            "room_id": self.room_id,
            "room_name": self.room.get("name"),
            "web_rid": self.room.get("web_rid"),
            "title": self.title,
            "author": self.author,
            "quality": self.quality,
            "quality_key": self.quality_key,
            "path": self.final_path,
            "size": self.file_size,
            "duration": self.duration,
            "retries": self.retries,
            "status": self.status,
            "error": self.error,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                        time.localtime(self.started_at)),
            "ended_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                      time.localtime(self.ended_at or time.time())),
        }

    # ------------------------------------------------------------ 状态快照
    def snapshot(self) -> dict:
        live_size = self.current_size()
        return {
            "session_id": self.session_id,
            "title": self.title,
            "author": self.author,
            "quality": self.quality,
            "status": self.status,
            "elapsed": self.elapsed(),
            "size": live_size,
            "parts": len(self.parts()),
            "retries": self.retries,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                        time.localtime(self.started_at)),
            "error": self.error,
        }


def check_disk(cfg: dict) -> tuple:
    """返回 (是否充足, 剩余GB)。"""
    root = cfg.get("record_dir") or os.path.join(config.BASE_DIR, "recordings")
    free = config.free_gb(root)
    return free >= float(cfg.get("min_free_gb") or 0), free


def _safe_rmtree(path: str):
    """尽量删除目录；删除被安全软件拦截时退化为改名搁置（rename 不被拦）。

    搁置目录命名为 .trash_<时间戳>_<原名>，留待下次启动时 purge_work_dir 再清，
    避免残留的临时分片（可达数 GB）长期占用磁盘。"""
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass
    if not os.path.isdir(path):
        return True
    try:
        parent = os.path.dirname(path)
        base = os.path.basename(path)
        os.rename(path, os.path.join(parent, ".trash_%d_%s" % (time.time(), base)))
        return True
    except OSError:
        return False


def purge_work_dir(cfg: dict, min_age_sec: int = 600) -> int:
    """清理上次异常退出遗留的临时分片目录。

    重要：本机安全软件会拦截 D:/切片素材 下的删除操作，直接 rmtree 会把启动
    流程挂起甚至让进程崩掉（2026-11-09 反复「服务起不来」的根因）。因此这里
    **完全不做删除**，只把整个 .work 目录改名搁置，再建一个空的 .work；
    rename 不受删除守卫影响，服务可立即正常启动。搁置目录 .trash_<ts>_work
    留待空闲时由人工或独立清理器处理，不占启动关键路径。
    """
    root = os.path.join(cfg.get("record_dir") or
                        os.path.join(config.BASE_DIR, "recordings"), ".work")
    if not os.path.isdir(root):
        return 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    if not names:
        return 0
    parent = os.path.dirname(root)
    trash = os.path.join(parent, ".trash_%d_work" % int(time.time()))
    try:
        os.rename(root, trash)
        os.makedirs(root, exist_ok=True)
        return len(names)
    except OSError:
        # rename 也失败（极少见）：宁可留着残留也不阻塞启动
        return 0


def ffmpeg_ok(cfg: dict) -> tuple:
    """启动自检：确认 FFmpeg 可用。"""
    ffmpeg = resolve_ffmpeg(cfg)
    try:
        out = subprocess.run([ffmpeg, "-version"], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=15,
                             creationflags=CREATE_NO_WINDOW)
        first = (out.stdout or "").splitlines()
        return True, (first[0] if first else "ok")
    except FileNotFoundError:
        return False, "未找到 FFmpeg，请安装后加入 PATH，或在设置里填写完整路径"
    except Exception as e:
        return False, "FFmpeg 自检失败：%s" % e
