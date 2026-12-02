# 课堂（网课）本地语音转文字

# ClassScribe 课堂语记 — v0.68

**[简体中文](#简体中文) | [日本語](#日本語) | [English](#english)**

Live lecture transcription for **Chinese / Japanese / English** classes, running entirely on your own Windows PC.

---

## 简体中文

### 这是什么
ClassScribe（课堂语记）是一款本地运行的课堂实时转写软件，专为中日英混合授课的大学课堂设计。老师在日语、中文、英语之间切换时自动识别语种；录音在后台独立运行，**切到 PPT、PDF、浏览器或最小化窗口都不会中断**。

你还在为付费软件的语音转文字担心吗，这款软件可以本地将中日英三语语音转文字

### 主要功能
- **像 Word 听写一样实时出字**：老师说话时，这句话的文字随说随出、不断变长；老师把整句话说完才保存为一句，不会因为停顿和口头禅把一句话切成「と。」「えと、基本的に。」这样的碎片。
  - 整句一起重新识别，比一小段一小段识别更准。
  - 自动去掉「えーと」「あのー」「まあ」「嗯」「um」等口头禅和结巴重复（如「アメリカアメリカ」）。
  - 有独显或高性能 CPU 时，后台大模型再精校一遍，原地替换为更准确的版本。
- **两种音源**：教室麦克风（带自动增益，可选降噪），以及系统内录（直接录制 Zoom、Teams、网课视频等电脑正在播放的声音）。录音中也能切换。
- **按硬件自动选择方案**（只保留两个模型）：
  - 普通 / 商务笔记本：SenseVoice-Small，一句话约 0.1 秒识别完，轻量、不会在静音时"编造"内容；
  - 有 NVIDIA 独显或高性能 CPU：SenseVoice 先出字，large-v3-turbo 在后台精校；启动时会自动测速，跟不上就只用 SenseVoice；
  - GPU 出错时会自动回退到 CPU。
- **专业词库**：内置 9 个领域、549 组中日英对照术语，包括政治学、政治思想史、中国政治、法学、经济学（微观/宏观/计量）、金融、商科会计等。
  - 支持自定义词库和「错词 => 正确词」自动纠正。
  - 专业术语只错一个字时自动改正（如「発展途両国」→「発展途上国」「文化財革命」→「文化大革命」）。
  - 笔记标题和课程标签会作为识别上下文，减少同音词错误。
- **桌面悬浮字幕**：始终置顶、半透明，可拖动、可缩放，边看课件边看字幕。
- **三语界面**：简体中文 / 日本語 / English，一键切换，不用重启。
- **防丢失**：每识别一句就立即保存；意外断电或关闭后，下次启动自动恢复。
- **导出**：纯文本 `.txt`、带时间轴的 Markdown `.md`、字幕 `.srt`、Word `.docx`。
- **录音文件转写**：直接把 `.m4a`、`.mp3`、`.mp4` 等文件拖进窗口即可。

### 使用方法
- **直接使用**：在 [Releases](../../releases) 下载 `ClassScribe-win64.zip`，解压后双击 `ClassScribe.exe`，无需安装 Python。
- **从源码运行**：双击 `run.bat`。第一次运行会自动创建运行环境并安装依赖。
- **自检**：`run.bat check`（加 `--audio` 测试录音，`--asr` 测试识别，`--ui` 显示悬浮窗）。
- **打包**：`build_release.bat`（SenseVoice 会自动打包进去）。

### 隐私
所有录音和识别都在本机完成，不会上传任何声音或文字。

---

## 日本語

### 概要
ClassScribe は、パソコン上だけで動く講義のリアルタイム文字起こしソフトです。日本語・中国語・英語が混ざる大学の授業向けに作られています。先生が言語を切り替えても自動で判別します。録音はバックグラウンドで動くので、**PowerPoint・PDF・ブラウザに切り替えたり、最小化したりしても止まりません**。

### 主な機能
- **Word の音声入力のようにすぐ文字が出る**：先生が話している文は、話すそばから文字が伸びていきます。一文を言い終えてから一文として保存するので、間や口癖で「と。」「えと、基本的に。」のように細切れになりません。
  - 一文まるごと認識し直すので、短く区切って認識するより正確です。
  - 「えーと」「あのー」「まあ」「嗯」「um」などの口癖や言い直し（「アメリカアメリカ」など）は自動で取り除きます。
  - GPU や高性能 CPU があれば、裏で高精度モデルがもう一度仕上げます。
- **2 つの音声入力**：教室のマイク（自動ゲイン、ノイズ低減は任意）と、PC の音声（Zoom・Teams・動画など、パソコンで再生中の音をそのまま録音）。録音中でも切り替えられます。
- **ハードウェアに合わせて自動設定**（モデルは 2 つだけ）：
  - 一般的なノート PC・ビジネス PC：SenseVoice-Small。一文あたり約 0.1 秒で軽く、無音で文字を作り出すこともありません；
  - NVIDIA GPU や高性能 CPU：SenseVoice ですぐ表示し、large-v3-turbo が裏で仕上げます。起動時に速度を測り、間に合わなければ SenseVoice だけを使います；
  - GPU でエラーが出たときは自動で CPU に切り替えます。
- **専門用語集**：9 分野・549 組の日中英対訳用語を内蔵しています（政治学・政治思想史、現代中国政治、法学、ミクロ・マクロ経済学、計量経済学、ファイナンス、経営・会計など）。
  - マイ用語集を追加でき、「誤 => 正」と書けば自動で修正します。
  - 専門用語が 1 文字だけ違うときは自動で直します（「発展途両国」→「発展途上国」など）。
  - ノートのタイトルと授業名が認識の手がかりになり、同音異義語の誤りが減ります。
- **字幕ウィンドウ**：常に最前面に表示される半透明の字幕バーです。ドラッグで移動、サイズ変更もできます。
- **3 言語の画面**：日本語 / 简体中文 / English を再起動なしで切り替えられます。日本語版 Windows では最初から日本語で表示されます。
- **停電しても安心**：一文ごとに保存しているので、次回起動時に自動で復元します。
- **書き出し**：テキスト `.txt`、タイムスタンプ付き Markdown `.md`、字幕 `.srt`、Word `.docx`。
- **録音ファイルの文字起こし**：`.m4a`、`.mp3`、`.mp4` などをウィンドウにドラッグするだけです。

### 使い方
- **すぐに使う**：[Releases](../../releases) から `ClassScribe-win64.zip` をダウンロードして展開し、`ClassScribe.exe` をダブルクリックします。Python のインストールは不要です。
  - 「Windows によって PC が保護されました」と出たら、「詳細情報」→「実行」を押してください。
- **ソースから実行**：`run.bat` をダブルクリックします（初回は自動で環境を準備します）。
- 詳しい使い方は `docs/使い方（日本語）.txt` をご覧ください。

### プライバシー
録音も文字起こしもすべてパソコン内で処理します。音声や文字を外部に送ることはありません。

---

## English

### What it is
ClassScribe is an offline, real-time lecture transcriber for classes that mix **Chinese, Japanese and English**. It detects the language of each sentence automatically. Recording runs in the background, so **switching to PowerPoint, PDFs or a browser, or minimising the window, never stops it**.

### Features
- **Live text like Word dictation**: the sentence being spoken grows on screen as the lecturer talks, and is saved as one sentence only when the lecturer has finished it — pauses and verbal tics no longer chop it into fragments.
  - The whole sentence is recognised again in one pass, which is more accurate than short pieces.
  - Fillers such as えーと, あのー, まあ, 嗯 and um, and stutters (アメリカアメリカ), are removed automatically.
  - With an NVIDIA GPU or a strong CPU, a larger model polishes each sentence in the background.
- **Two inputs**: a classroom microphone (auto gain, optional noise reduction) or PC audio via WASAPI loopback (Zoom, Teams, lecture videos). You can switch even while recording.
- **Hardware-adaptive** (just two models):
  - ordinary / business laptops: SenseVoice-Small, about 0.1 s per sentence, light, and it never invents text on silence;
  - NVIDIA GPU or powerful CPU: SenseVoice shows the text instantly and large-v3-turbo polishes it in the background. Speed is benchmarked at start-up; if Whisper cannot keep up, only SenseVoice is used;
  - if the GPU fails to initialise, ClassScribe falls back to the CPU automatically.
- **Subject glossaries**: 549 trilingual terms in 9 domains (political science and political thought, Chinese politics, law, micro/macroeconomics, econometrics, finance, business and accounting).
  - Add your own glossary, including `wrong => right` correction rules.
  - Terms recognised with one wrong character are repaired automatically (発展途両国 → 発展途上国).
  - The note title and course tag are used as context, which reduces homophone errors.
- **Floating captions**: an always-on-top, translucent caption bar that you can move and resize.
- **Trilingual UI**: 简体中文 / 日本語 / English, switchable instantly without a restart.
- **Crash-safe**: every sentence is saved immediately and restored after a power cut.
- **Export**: `.txt`, timestamped Markdown `.md`, `.srt` subtitles and Word `.docx`.
- **File transcription**: drop a `.m4a`, `.mp3` or `.mp4` file onto the window.

### Getting started
- **Ready to run**: download `ClassScribe-win64.zip` from [Releases](../../releases), unzip it and double-click `ClassScribe.exe`. No Python install is needed.
- **From source** (Windows): double-click `run.bat`. The first run creates `.venv` and installs the dependencies.
- **Self-check**: `run.bat check [--audio] [--asr] [--ui]`.
- **Build a release**: `build_release.bat` produces `release\ClassScribe-win64.zip`.

### Privacy
Everything runs locally. No audio or text ever leaves your computer.

---

### Project layout

| Path | Purpose |
|---|---|
| `backend/recorder.py` | Background pipeline: capture → VAD segmentation → instant draft + Whisper final |
| `backend/audio_capture.py` | Microphone and WASAPI loopback capture (PyAudioWPatch → soundcard → sounddevice) |
| `backend/transcriber.py` | faster-whisper engine, zh/ja/en language policy, SenseVoice drafts |
| `backend/hardware.py` | GPU/CPU detection and model tiers |
| `backend/glossary.py`, `glossary/*.txt` | Glossaries → hotwords, prompt context and correction rules |
| `backend/overlay.py` | Always-on-top caption bar (Tkinter) |
| `backend/i18n.py`, `locales/*.json` | zh-CN / ja-JP / en-US language packs |
| `backend/recovery.py` | Crash-safe WAV writing and sentence journal |
| `launcher.py`, `selfcheck.py` | Desktop launcher, diagnostics |
| `ClassScribe.spec`, `build_release.bat` | PyInstaller packaging |

Your notes (`data/`) and the downloaded models (`models/`) are kept out of the repository by `.gitignore`.
