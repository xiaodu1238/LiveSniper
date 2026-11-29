# 直播哨兵 · LiveSentinel

<p align="center">
  <b>Windows 上跑得起来的直播监控与自动录制工具</b><br>
  开播即录 · 下播即停 · 断流自愈 · 风控兜底 · 零第三方依赖<br>
  <sub>当前适配：抖音直播（LiveSentinel for Douyin Live）</sub>
</p>

![控制台截图](docs/screenshot.png)

把直播间地址丢进去，它负责在后台盯着：开播自动录制、下播自动收尾、断流自动重连，录完推一条消息告诉你文件在哪。全程网页控制台操作，浏览器一开就能管。

> **English**: A Windows-native live-stream monitor & auto-recorder. Starts recording when the stream goes live, stops gracefully when it ends, reconnects on network failure. Web console, zero third-party dependencies (Python stdlib + FFmpeg only). Currently supports Douyin Live. See [使用说明](#快速开始) — the console UI is Chinese; a full English guide is planned (PRs welcome).

---

## 特性一览

| 特性 | 说明 |
|---|---|
| **开播即录** | 轮询探测 + 状态去抖，命中开播自动拉起 FFmpeg 无损录制 |
| **断流自愈** | 双判据断流检测（进程退出 / 文件停止增长），区分「下播」与「网络抖动」，指数退避重连，分片无缝续录 |
| **风控兜底** | 登录态同步 + CDP 驱动本机真实浏览器渲染解析，标准库实现、无需 Selenium |
| **网页控制台** | 单文件 HTML，实时状态灯、录制进度、录像记录、弹幕面板，手机局域网也能看 |
| **守护进程** | 服务挂掉自动拉起，开机自启，判活只看端口不猜进程 |
| **TS 分片直拼** | 中途断流重连时间轴回绕时自动改走 remux 合并，成品文件完整可播 |
| **消息推送** | 8 通道 × 6 类事件（Server酱 / Bark / 钉钉 / 企微 / 飞书 / Telegram / Gotify / Webhook） |
| **弹幕捕获** | 直播间聊天消息尽力解析，控制台实时展示 |
| **零第三方依赖** | 纯 Python 标准库 + FFmpeg，唯一的可选依赖是 `cryptography`（cookie 绕过用） |

---

## 快速开始

### 方式一：免安装 exe（推荐小白）

1. 到 [Releases](https://github.com/xiaodu1238/LiveSentinel/releases/latest) 下载 **LiveSentinel.exe**（约 12 MB），放到任意可写目录
2. 同目录放一个 `ffmpeg.exe`（[下载地址](https://www.gyan.dev/ffmpeg/builds/)，选 release essentials 里的 ffmpeg.exe）
3. 双击 exe，浏览器自动打开控制台
4. 设置 → 登录 → 扫码同步登录态（强烈建议，录制更稳定）

### 方式二：从源码运行

前置条件：**Python 3.9+** 和 **FFmpeg**（放到程序目录或加入 PATH）。

```bash
git clone https://github.com/你的用户名/LiveSentinel.git
cd LiveSentinel

# Windows：双击 启动.bat（或 静默启动.vbs 无黑窗口）
# 其他平台 / 手动：
python app.py --start
```

浏览器会自动打开控制台（默认 `http://127.0.0.1:8765`）。

### 打包 exe

```bash
pip install pyinstaller
python -m PyInstaller --onefile --windowed --name LiveSentinel \
  --add-data "web;web" --noupx app.py
```

产物在 `dist/LiveSentinel.exe`。exe 会在所在目录自动创建 `data/`（配置与日志）和 `recordings/`（录像），放到无写入权限的目录时数据自动改存 `%APPDATA%\LiveSentinel`。

可选依赖（仅 cookie 绕过用，缺失时该功能静默降级）：

```bash
pip install cryptography
```

### 第一步：登录抖音（重要）

抖音已对未登录请求收紧风控，**录制强烈建议先登录**：控制台 → 设置 → 「登录抖音」→ 扫码 → 「同步登录态」。登录态保存在本机，不上传任何服务器。

---

## 怎么加一个主播（重点）

抖音有好几种链接，稳定性完全不同，这也是大多数人以为「房间号每场都会变」的原因：

| 你粘贴的东西 | 稳定性 | 说明 |
|---|---|---|
| **主播主页分享链接**<br>`v.douyin.com/xxxx` | **推荐** | 手机进主播主页 → 分享 → 复制链接。工具自动反查主播抖音号，换算成固定直播间地址，之后每场开播自动监控 |
| **直播间地址 / 抖音号**<br>`live.douyin.com/123456` | **固定** | 网址里那串数字就是主播的抖音号，跟着主播走，支持字母号（如 `cctv_video`），填一次长期有效 |
| 直播间分享短链<br>`v.douyin.com/yyyy` | 会变 | 每场开播重新生成，粘贴后自动解析成固定地址 |
| 19 位纯数字 | 会变 | 直播伴侣里的「直播间 ID」，每场都换，只能监控当前这一场 |
| 主播主页网页链接<br>`douyin.com/user/MS4wLjAB...` | 固定 | 同抖音号 |

**工具会自动记住每个直播间绑定的主播身份。** 万一房间号被平台回收给了别人，它会立刻停录并推送告警，不会把别人的直播录进来。地址失效时点「换链接」换新地址，清晰度、监控时段等设置全部保留。

---

## 界面功能

| 区域 | 能做什么 |
|---|---|
| 顶部 | 启动/停止监控引擎、暂停轮询（不删配置）、一键探测全部房间 |
| 添加直播间 | 支持粘贴完整网址、短链或纯房间号；自动读取主播名；可设清晰度与监控时段 |
| 监控列表 | 实时状态灯、录制进度（时长/大小/分片数/重连次数）、单房间探测、立即录制、停用、移除 |
| 录像记录 | 每场录制的时长、大小、文件路径，一键定位文件 |
| 弹幕面板 | 直播间聊天消息实时滚动（尽力解析，不保证 100% 结构化） |
| 设置 | 轮询间隔、开播高峰加密探测、清晰度、并发数、分片时长、断流判定、磁盘下限、登录抖音 |
| 消息推送 | 8 种通道，可加多个，每个都能单独测试 |

---

## 命令行用法

```bash
python app.py                 # 启动控制台并打开浏览器
python app.py --start         # 启动并立即开始监控
python app.py --no-browser    # 不打开浏览器（适合挂在服务器上）
python app.py --port 8765     # 指定端口
python app.py --check https://live.douyin.com/123456   # 只探测，不启动服务
```

`--check` 输出示例：

```
房间标识：646454278948（网页房间号）
状态    ：直播中
主播    ：某某主播
标题    ：直播标题
在线人数：2万
可用清晰度：
  FULL_HD1  原画  http://pull-flv-f13.douyinliving.com/...
  HD1       高清  http://...
将使用：原画
```

---

## 输出文件

```
recordings/
  主播名/
    2026-09-14/
      112027_直播标题.ts
```

**为什么录 TS 而不是 mp4？** TS 是流式封装，索引不写在文件尾部：进程被强杀也不会产生废文件，断流时已录部分永远完整可播。mp4/mov 的索引表在文件末尾，中断即空壳。所以本工具**先写 TS 分片，结束后合并**；分片时间轴有回绕时自动改走逐段 remux 合并，保证成品完整。

需要其它格式时，无损转封装秒级完成：

```bash
ffmpeg -i input.ts -c copy -movflags +faststart output.mp4   # 转 mp4
ffmpeg -i input.ts -vn -c:a copy output.m4a                  # 只要音频（省约 90% 体积）
```

---

## 工作原理

```
┌────────────┐   轮询(带抖动)   ┌──────────┐   fetch_room()   ┌───────────┐
│ monitor.py │ ───────────────▶ │ douyin.py │ ───────────────▶ │ 抖音服务端 │
│  调度/去抖  │                  │  解析器    │◀─────────────── │           │
└─────┬──────┘                  └────┬─────┘   房间状态/流地址  └───────────┘
      │ 开播                          │ 失败
      ▼                              ▼
┌────────────┐   -c copy 分片   ┌──────────────┐   CDP 渲染兜底   ┌──────────────┐
│recorder.py │ ───────────────▶ │  FFmpeg      │                  │cdp_browser.py│
│  录制会话   │                  │  TS segments │                  │ 本机真浏览器  │
└─────┬──────┘                  └──────────────┘                  └──────────────┘
      │ 结束/断流
      ▼
┌────────────┐        ┌──────────┐
│ TS 合并     │──────▶ │ notify.py │ ──▶ Server酱/Bark/钉钉/企微/飞书/TG/...
└────────────┘        └──────────┘
```

**取流**（`douyin.py`）：① 直播间页 SSR → 解析内嵌 React Flight 数据流（兼容 `d:`/`e:` 前缀）拿房间状态与多档 flv 拉流地址；② 19 位 room_id → reflow 接口。页面被风控污染或返回空壳时，自动降级到 **CDP 真浏览器渲染**：驱动本机 Chrome/Edge 无头加载直播间页，从渲染后的 DOM 提取数据（标准库 WebSocket 实现 CDP，不依赖 Selenium）。

**录制**（`recorder.py`）：FFmpeg `-c copy` 直写 TS 分片，不重编码，CPU 占用极低。断流双判据：FFmpeg 进程退出 **或** 输出文件连续 25 秒无增长（只看进程会漏掉「进程活着但流死了」）。重连前先探测房间状态：主播下播 → 立即收尾出成品；网络抖动 → 指数退避（5s→10s→…上限 160s），`-segment_start_number` 续接分片编号。

**守护**（`guardian.py`）：单次或 `--loop` 常驻，判活只看端口是否真的 LISTENING + HTTP 是否可达，绝不凭「有没有 python 进程」下结论；拉起失败自动换解释器候选重试。可注册开机自启。

**探测频率**：默认间隔 150s + 30% 随机抖动，可配置「开播高峰时段」加密到 30s——频率是风控的总根源，工具内置了错峰与退避策略。

---

## 配置文件

所有配置存 `data/config.json`，可直接编辑，关键项：

```jsonc
{
  "interval": 150,         // 轮询间隔（秒）
  "jitter": 0.3,           // 轮询抖动比例（避免固定频率被风控）
  "burst_windows": [["20:00", "22:00"]],  // 开播高峰时段，探测自动加密
  "burst_interval": 30,    // 高峰时段轮询间隔
  "quality": "AUTO",       // 全局清晰度：AUTO / FULL_HD1 / HD1 / SD1 / SD2
  "segment_seconds": 1800, // 中间分片时长
  "max_concurrent": 3,     // 最大并发录制路数
  "stall_timeout": 25,     // 输出多少秒无增长判定断流
  "max_retries": 8,        // 单场最大重连次数
  "min_free_gb": 5,        // 磁盘余量下限，低于则暂停新录制
  "autostart": false,      // 启动后自动开始监控

  "rooms": [
    {
      "web_rid": "123456",
      "name": "备注名",
      "quality": "",                       // 留空跟随全局
      "enabled": true,
      "schedule": {
        "days": [1, 2, 3],                 // 1=周一…7=周日；空数组=每天
        "windows": [["20:00", "23:00"]]    // 空数组=全天；支持跨天如 22:00-02:00
      }
    }
  ],

  "notify": {
    "enabled": true,
    "events": ["live_start", "record_done", "record_failed"],
    "channels": [
      { "kind": "dingtalk", "webhook": "https://oapi.dingtalk.com/robot/send?access_token=xxx" }
    ]
  }
}
```

局域网访问控制台：

```jsonc
"web_host": "0.0.0.0",
"web_port": 8765,
"web_token": "自己设置一个口令"    // 访问需带 ?token=口令
```

---

## 消息推送

支持通道：**Server酱、Bark、钉钉机器人、企业微信机器人、飞书机器人、Telegram、Gotify、通用 Webhook**。控制台里选类型、填参数、点「测试」即可验证。

| 事件 | 默认 | 内容 |
|---|---|---|
| 开播 | 开 | 主播、标题、清晰度、在线人数、直播间链接 |
| 录制完成 | 开 | 时长、大小、分片数、文件完整路径 |
| 录制失败 | 开 | 失败原因、已录时长、部分文件路径 |
| 磁盘告警 | 开 | 剩余空间 |
| 开始录制 / 断流重连 | 关 | 进度详情 |

同一房间 60 秒内同类型事件自动去重，断流重连不刷屏。

---

## 项目结构

```
LiveSentinel/
├── app.py           # 入口：命令行参数、HTTP 服务启动
├── server.py        # 网页控制台后端（标准库 http.server）
├── monitor.py       # 监控调度：轮询、去抖、错峰、重连策略
├── recorder.py      # 录制会话：FFmpeg 分片、断流检测、TS 合并/remux
├── douyin.py        # 抖音解析：SSR React Flight / reflow 接口 / 渲染兜底
├── cdp_browser.py   # CDP 驱动本机 Chrome/Edge（标准库实现）+ 登录态
├── bypass.py        # 读取本机浏览器 cookie（DPAPI，Windows，可选）
├── chat.py          # 弹幕捕获（webcast 长连接，尽力解析）
├── notify.py        # 消息推送（8 通道，失败重试 + 去重）
├── guardian.py      # 守护进程：判活 + 自动拉起
├── gui.py           # 备用 tkinter 桌面界面（网页控制台的替代品）
├── config.py        # 配置管理（原子写入）
├── web/index.html   # 单文件网页控制台
└── LiveSentinel.spec        # PyInstaller 打包配置
```

新增平台：`douyin.py` 对外只暴露 `fetch_room()` 和 `pick_stream()` 两个函数，写一个同签名的模块即可接入，上层监控与录制逻辑不用改。

---

## 常见问题

**Q：添加房间时提示「探测失败」**
先用 `python app.py --check <地址>` 看具体报错。常见原因：网络不通、房间号写错、请求过频被临时限制（稍等几分钟再试）。

**Q：一直显示「未开播」，但主播明明在播**
优先检查登录态：控制台 → 设置 → 「登录抖音」。未登录时抖音可能返回空壳页，工具会静默判定未开播。登录后仍有问题，运行 `--check` 看能否取到清晰度列表。

**Q：录制中频繁「断流重连」**
调大「断流判定」秒数（如 40），或换更低清晰度档位。

**Q：录像文件打不开**
`ffmpeg -v error -i 文件.ts -f null -` 检查。只有结尾几帧报错是停止录制时的截断半帧，属正常现象。

**Q：探测请求会不会把账号搞出风控？**
工具内置三层防护：随机抖动轮询、开播高峰外低频探测、验证码错误强制长退避。请勿自行把轮询间隔调得过低——频率是风控的总根源。

---

## 使用声明

本项目仅供个人学习与合法用途。使用者应遵守目标平台的服务协议与《著作权法》相关规定，不得用于商业传播、二次分发或任何侵犯权利人权益的场景。

软件不提供绕过付费内容、破解权限或规避风控的功能；请求频率已限制在合理范围内（随机抖动 + 指数退避）。cookie 相关功能仅读取**本机已登录浏览器**的公开会话凭据用于正常访问，不涉及任何破解。

请自行确保你的使用方式符合当地法律法规。

## 许可证

[MIT](LICENSE)
