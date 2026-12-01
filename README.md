# 课堂语记 ClassScribe v0.67 — 中 / 日 / 英 课堂实时转写

本地运行、切屏不中断、按硬件自动选择识别方案的课堂转写工具。

## 架构

```
采集线程 (WASAPI 麦克风 / 系统内录)  →  处理线程 (重采样·高通·降噪·AGC·崩溃安全 WAV·Silero VAD 断句)
                                      →  识别线程 (faster-whisper，语种判定 + 词库 hotwords + 上下文)
                                      →  SQLite + 恢复日志  →  事件总线 → 主窗口 (WebSocket) / 置顶悬浮字幕 (Tk)
```

- **录音完全在后台进程里跑**：不再依赖浏览器页面。切到 PPT / PDF / 游戏、最小化或关掉主窗口都不会停。
  录音期间调用 `SetThreadExecutionState` 防止自动睡眠，关闭 Windows 11 EcoQoS 后台降频，并把进程优先级提到 ABOVE_NORMAL。
- **双音源**：麦克风（可选设备、增益、自动增益、可选降噪）和系统内录（WASAPI Loopback，基于 PyAudioWPatch，soundcard 作备用）。
  录制前或暂停时都能切换，录制中切换会自动无缝衔接。界面上有实时电平表和人声指示灯。
- **硬件自适应**：
  - NVIDIA 显卡且显存 ≥ 8 GB：CUDA + float16，`large-v3-turbo`，beam 5；
  - 显存 4–8 GB：int8_float16；
  - 没有独显：CPU + int8，`small` 或 `base`，2–4 线程，避免笔记本风扇狂转；
  - GPU 初始化后会先做一次真实解码；缺 cuBLAS / cuDNN、显存不足等错误会**自动回退到 CPU**。
  - 设置里可以手动选「自动 / GPU 加速 / CPU 省电」和模型；模型首次使用时自动下载，带进度条，huggingface.co 不通时自动换 hf-mirror.com。
- **中日英混合**：每句话用 Whisper 自己的语种概率在 zh/ja/en 中选择，再结合最近几句的“当前授课语言”做平滑（短句跟随上下文）。
  不再把整句强制锁成错误的语种，所以日语句子里的英文术语会保留英文。
- **词库**：内置中日英对照的 9 个领域（课堂通用、政治学/政治思想史、中国政治、法学、微观、宏观、计量/统计、金融、商科/会计），共 517 组术语；笔记标题和课程标签会自动决定优先使用哪些领域，并作为识别上下文。
  加上自定义词库（支持 `中文 | 日本語 | English` 三语对照、`错词 => 正确词` 纠错、导入 txt/csv），按 token 预算拼成 `hotwords`，
  最近真正出现过的术语会优先放进去。上一句话作为 `initial_prompt` 提供上下文。
- **防幻觉**：只有 Silero VAD 判定为人声的片段才送进解码器；另外做 no_speech / logprob 过滤，屏蔽“ご視聴ありがとうございました”“请不吝点赞”这类训练数据残留，并压缩重复循环。
- **三语界面**：`locales/zh-CN.json`、`ja-JP.json`、`en-US.json`，覆盖主窗口、悬浮窗、提示、错误和导出文件表头，切换后立即生效，不用重启。
- **防丢失**：每句话同时写入 SQLite（WAL 模式）和恢复日志（fsync）；WAV 每 2 秒更新一次文件头并 fsync。下次启动会自动恢复。
- **导出**：`.txt`、带时间轴的 `.md`、`.srt`，以及 Word（`.docx`）。

## 开发运行

```bat
run.bat            :: 第一次运行会创建 .venv 并安装依赖，然后启动桌面模式
run.bat check      :: 自检（加 --audio 测试录音，--asr 用你自己的录音测试识别，--ui 显示悬浮窗）
run.bat web        :: 局域网模式（声音仍在这台电脑上采集，平板或手机浏览器可以查看实时字幕）
```

装有 NVIDIA 显卡时，`run.bat` 会额外安装 `requirements-gpu.txt`（cuBLAS + cuDNN 的 pip 包，不需要装 CUDA Toolkit）。
**像 Word 听写一样的实时出字**：说话时 SenseVoice-Small 每 0.25 秒刷新一次临时字幕；一句话说完，立刻先显示它的草稿（虚线框），同时 Whisper 在后台精校，几秒后用准确版本原地替换。SenseVoice 和 Whisper 在两个线程里并行，互不等待。首次使用会自动下载 SenseVoice（228 MB），打包时会一起打进去。

## 打包给朋友

```bat
build_release.bat                     :: → release\ClassScribe-win64.zip
build_release.bat --with-model small  :: 把 models\small 一起打进去，朋友那边不用再下载
```

打包后是一个文件夹（onedir），里面有：`ClassScribe.exe`（没有控制台窗口）、`ClassScribe-debug.exe`（带日志窗口）、`使い方（日本語）.txt`。
打包脚本会先对源码做一次自检，打包完再对生成的 exe 做一次自检。
`ClassScribe.exe --selfcheck` 可以随时生成诊断报告。

## 目录

| 路径 | 内容 |
|---|---|
| `backend/recorder.py` | 后台录音流水线、断句、识别队列 |
| `backend/audio_capture.py` | 麦克风 / WASAPI Loopback 采集（PyAudioWPatch → soundcard → sounddevice） |
| `backend/dsp.py` · `backend/vad.py` | 重采样、高通滤波、降噪、AGC；Silero VAD 流式检测 |
| `backend/transcriber.py` · `backend/hardware.py` | faster-whisper 引擎、语种策略；硬件检测与分级方案 |
| `backend/glossary.py` · `glossary/*.txt` | 词库 → hotwords / prompt / 纠错 |
| `backend/recovery.py` | 崩溃安全 WAV、恢复日志 |
| `backend/overlay.py` | 置顶悬浮字幕（Tkinter） |
| `backend/i18n.py` · `locales/*.json` | 三语界面 |
| `launcher.py` | 桌面模式（主窗口 + 悬浮窗 + 生命周期管理）/ Web 模式 |
| `selfcheck.py` | 自检 |
| `ClassScribe.spec` · `build_release.bat` | PyInstaller 打包 |

数据都在 `data/` 里（`lectures.db`、`audio/`、`settings.json`、`custom_glossary.txt`、`logs/`），模型在 `models/` 里。和旧版本的数据库兼容。
