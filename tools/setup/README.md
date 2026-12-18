# Windows 复现脚本

补 `教程/00-复现向导.md` 阶段 6 和阶段 4 里原来标「手动建环境」的两步，外加一个把它们（和 WSL 脑）串起来的总入口。所有脚本都只准备环境，不启动、不重启任何服务。

## 一键安装（先 `-DryRun` 演练）

`tools/setup/install_all.ps1` 按阶段跑；根目录 `一键安装.bat` 是薄壳，只把参数原样转给这个 ps1（GBK + CRLF，和 `一键启动.bat` 一致）。生产机上也请先 `-DryRun`，确认要动哪些路径再真跑。

| 阶段 | 做什么 | 已装好时 |
|---|---|---|
| `preflight` | 查 git、node/pnpm、uv、nvidia-smi、wsl 和 WSL 发行版；缺的给官方下载地址。uv 是耳朵 / TTS 阶段的硬前提，WSL/发行版是脑阶段的硬前提 | 照常检查，不装系统软件 |
| `stt` | 调 `setup_stt_runtime.ps1` 建耳朵的 uv 环境（`ear/.venv`） | 打印 `[skip]` |
| `tts` | 调 `setup_tts_env.ps1` 建 `tts/stream/.venv` 与 `tts/irodori-v5/.venv` | 两套 venv 依赖均齐全时 `[skip]` |
| `brain` | 在 WSL 里跑 `brain/install.sh` 和 `deploy.sh` | 两个脚本自身幂等，会打印 `[skip]`/`未变` |
| `templates` | `config/local.env.example` -> `config/local.env`；脑模板由 `deploy.sh` 在目标缺失时放 | 目标已存在就 `[skip]`，不覆盖 |

```powershell
# 只演练：不下载、不写仓库文件、不执行 WSL 安装
.\一键安装.bat -DryRun

# 只跑部分阶段（逗号分隔；带空格的列表整体加引号；阶段名：preflight, stt, tts, brain, templates）
.\一键安装.bat -DryRun -Only preflight,stt,tts
.\一键安装.bat -DryRun -Skip brain

# 真装（install.sh 要 root；默认 WSL 用户不是 root 时加 -WslUser root）
.\一键安装.bat -WslUser root
```

- `-DryRun` 会把有 `-DryRun` 的子脚本真的以 `-DryRun` 调起，方便看它们的计划；`deploy.sh` 即使 `DRY_RUN=1` 也会 `mkdir` 目标目录，所以总入口在 `-DryRun` 下只打印脑的命令、不执行。
- `-Only` / `-Skip` 同时给时，先取 `Only` 再减 `Skip`；`preflight` 也是可选阶段，用 `-Only` 时想检查就把它列进去。
- `-Distro`（默认 `Ubuntu`）、`-WslUser`、`-BrainHome`（默认 `/root/albion-pi`）按需覆盖。
- 脑阶段用 `/mnt/<盘>/...` 路径调 WSL 里的脚本。如果 WSL 的 `/etc/wsl.conf` 关了 `automount`（`/mnt/c`、`/mnt/d` 不是 Windows 盘），脚本会先警告/报错；先从 Windows 路径能访问的位置跑，或打开自动挂载。
- 任一阶段失败会打印 `[FAIL] 阶段 <名字>：<原因>` 并停住，不继续后面的阶段。
- 脚本不装 Git/Node/WSL/显卡驱动，不构建桌面壳，也不拉起服务。收尾会打印还要手动做的事：壳看 `docs/SHELL_FIRST_RUN.md`，OpenViking 看 `memory/templates/ov.conf.example`，视觉机看 `eyes/vision-server/README.md`，权重看 `docs/REBUILD.md`。
- `config/local.env` 是 Windows 侧唯一环境变量文件（不入库）：`launch/load_env.bat` 会在每个服务启动 bat 开头加载它，真环境变量优先；改完重启对应服务即可（细节见 `docs/REBUILD.md`）。
- `一键安装.bat` 不带参数时就是真装；只想演练务必带 `-DryRun`。

## 耳朵的 Python 环境（阶段 6）

`ear/.venv` 是耳朵 `ear/whisper_serve.py` 专属的 uv 环境（Python 3.10，CPU 版 torch + funasr，约 1.24 GB；眼睛和 check_all 用系统 Python，不再借用旧的 GSV runtime）。重建：

```powershell
# 先看要做什么，不下载、不写文件
powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_stt_runtime.ps1 -DryRun

# 建到默认位置 ear/.venv
powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_stt_runtime.ps1

# 已存在时默认不覆盖；要重建才加 -Force
powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_stt_runtime.ps1 -Force
```

- 默认用 `uv sync --directory ear --locked`，锁文件对不上就失败，不静默换版本。依赖版本的唯一真相是 `ear/pyproject.toml` 与 `ear/uv.lock`。
- 建好后用解释器导入耳朵实际依赖（`funasr`、`faster-whisper` 等）自检并确认模型目录存在。
- `-Check` 只检查已有环境能否 import，不同步；`-Unlocked` 允许重新解析依赖；`-Root` 可覆盖耳朵目录。
- 重建前先停耳朵服务；启动仍按 `教程/00-复现向导.md` 用 `launch/silent_run.ps1`，不要在本脚本里拉起服务。

## TTS 环境（阶段 4）

默认建两套 Python 3.12 环境（旧 v4.1 `tts/irodori/.venv` 不再是默认安装项）：
- `tts/stream/.venv`：轻量服务 venv（`:9881` 桥 + `:9885` 流式网关，按 `tts/stream/pyproject.toml` + `uv.lock` 锁定）
- `tts/irodori-v5/.venv`：Irodori v5 后端 venv（`:9889` 后端，按上游 commit `7b511d3` 克隆并同步）

```powershell
# 只打印将执行的命令
powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_tts_env.ps1 -DryRun

powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_tts_env.ps1
```

- 先检查 `uv` 在 PATH、`nvidia-smi` 驱动可见；不是 RTX 50 系会打印提示：`tts/irodori-v5/uv.lock` 和 `--extra cu128` 是照参考部署的 50 系锁的，换卡先确认 wheel 的 CUDA 版本与驱动匹配。
- 默认依次执行 `uv sync --directory tts/stream --frozen`，若 `tts/irodori-v5` 尚未克隆则拉取 `Aratako/Irodori-TTS` 并 checkout `7b511d3b3dda66a0e66b50e7c20a8e6b4229c8a1`，再在 `tts/irodori-v5` 执行 `uv sync --frozen --extra cu128 --python 3.12 --no-install-package silentcipher`（其 `uv.lock` 已随 `gradio` 锁定 `fastapi==0.129.2` 与 `uvicorn==0.41.0`；`--no-install-package silentcipher` 是有意的：本项目合成音频不加水印，上游 `irodori_tts/watermark.py` 把该包当可选依赖，缺包自动跳过；v4.1 回退分支用 `IRODORI_WATERMARK=0` 关）。
- `-SkipStream`、`-SkipV5` 可只建其中一套；`-V5Dir`、`-StreamDir`、`-Extra`、`-V5Python` 可覆盖默认值。
- 建完环境后按 `教程/00-复现向导.md` 阶段 4 用 `launch/silent_run.ps1` 起后端和桥；本脚本不会重启正在跑的服务，也不下载模型权重。

## 相关的路径参数化

这几处原来写死作者机器的值，现在都可以用环境变量覆盖，默认值不变：

| 文件 | 变量 | 默认 |
|---|---|---|
| `widget/AlbionStatus.vbs` | `ALBION_PYTHONW` | 先找 PATH 里的 `pythonw.exe`/`pyw.exe`/`py.exe`，再退回 `%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe` |
| `widget/albion_status_widget.pyw` | `ALBION_WSL_DISTRO` | `Ubuntu`（拼成 `\\wsl.localhost\<发行版>\root\albion-pi\state\widget.json`） |
| 同上 | `ALBION_WIDGET_SNAPSHOT` | 整个快照路径，优先于 `ALBION_WSL_DISTRO` |
| `eyes/capture_agent.py` | `ALBION_FFMPEG` | `D:/ffmpeg-2026-03-22-git-9c63742425-full_build/bin/ffmpeg.exe`（不存在时用 PATH 里的 `ffmpeg`） |
| 同上 | `ALBION_CAM` | `FHD Camera` |
| 同上 | `ALBION_CAM_ROTATE` | `90`（只接受 0/90/180/270） |

挂件的 Python 依赖见 `widget/requirements.txt`：Pillow 与参考部署一致（12.3.0）；numpy 本机装的是 1.26.4，但它在 Python 3.13 上连 import 都会失败，所以清单里按解释器分叉——3.13 用 2.5.4（已实测 `--check` 通过），旧解释器仍锁 1.26.4。
