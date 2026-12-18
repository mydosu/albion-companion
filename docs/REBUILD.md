# 从仓库重建阿尔比恩

仓库恢复源码、测试及不含凭据的定制代码；自训权重只在作者的私有仓库 `mydosu/Albion-Companion-Wife` 的 Releases，别人需要自己训练（见 `教程/`）。
基础模型、角色模型、参考音频、环境和她的私人数据需要另外准备。
文件与 SHA256 在 `config/rebuild/assets.json`，实际包版本在同目录 environment JSON。
本次核实当前机器、源码、权重哈希及测试，没有抹掉环境做整机重装。

## 克隆与选择版本

新机器需要 Git、GitHub CLI，使用本机已授权登录；不要把 token 写进命令或 URL。
已有生产目录时先另选验证目录，不覆盖生产。

```powershell
gh repo clone mydosu/albion-companion D:\AI\Wife
Set-Location D:\AI\Wife
git log -5 --oneline
# 复现交付时：git checkout <目标提交SHA>
python tools/check_repository.py
```

当前生产仍有 `D:\AI\Wife`、`%USERPROFILE%` 和 WSL `/root/` 的绝对路径。
本机重建按这些路径部署；若换根目录，搜索各路径的斜杠/反斜杠拼写，逐一配置实际入口并验证。
不要把迁移测试目录等同于实现了任意目录安装。

## 桌面壳

本机 Node `22.23.2`、pnpm `10.32.1`；`shell/package.json` 声明 `pnpm@11.24.0`。
此差异已登记，未修改包管理器与 lockfile。干净环境以仓库声明和锁文件为准；
若声明版本不可用，先在隔离目录核实兼容性，不能盲目重写锁文件。
先恢复下一节的角色资产（含两份模型 zip 与 `author-models/`；只有一个检出不用跑同步脚本，若在 git 工作树或第二个检出里打包，`shell/.gitignore` 会挡掉 `.env.local`、两份 zip 与 `author-models/`，`tools/sync-shell-private-assets.ps1` 是把主检出私密资产拷进工作树的脚本，但里面的 `$files` 清单照作者自己的 8 份资产写死、缺任一份即中止，工作树里要么手动拷这几项，要么先按自己的资产改 `$files` 再跑），然后执行：

```powershell
Set-Location D:\AI\Wife\shell
pnpm install --frozen-lockfile
pnpm -F @proj-airi/stage-tamagotchi build:unpack
```

产物预期在 `shell/apps/stage-tamagotchi/dist/win-unpacked/airi.exe`。
`node_modules`、`out`、`dist` 不在 Git；克隆后重新安装/构建。
本次没有重打包或替换正在运行的 exe。

## 权重与 Windows 环境

Release 附件名与本地路径不同；工具按清单恢复 33 个权重并核验 SHA256。
LoRA 到 `outputs/<训练名>/checkpoint_<步骤>/adapter_model.safetensors`；
speaker 到 `outputs/<训练名>/checkpoint_<步骤>.speaker.safetensors`。
必需的 `adapter_config.json` 已保存到 `config/rebuild/adapters/`，安装时一起恢复。

```powershell
Set-Location D:\AI\Wife
python tools/restore_weights.py --download --install
python tools/restore_weights.py
```

下载缓存在忽略的 `.local/downloads/weights-v1/`。只安装缺失文件，拒绝覆盖不同版本。
仅自训权重成功不代表全部资产已齐，遇到基础/角色资产缺失仍返回非零。
以下从你的合法私人离线备份或对应来源恢复：

| 位置 | 恢复内容 |
|---|---|
| `tts/irodori/checkpoints/model.safetensors` | 仅旧 v4.1 回退（`ALBION_TTS_ENGINE=v4`）用；默认 `v5` 不需要它（v5 底模见下文） |
| `shell/packages/stage-ui/src/assets/live2d/models/albion.zip` | 本机角色 Live2D 包 |
| `shell/packages/stage-ui/src/assets/spine/models/albion-spine-38.zip` | 本机角色 Spine 包（装扮 B） |
| `shell/packages/stage-ui-spine/src/assets/author-models/` | 派生交互 spec（`albion-spec-a.json`、`albion-spec-b.json`）、装扮 A（`albion-spine-38-costume-a.zip`）与触摸语音（`voice/*.wav`）；前几项由 `Model.vue:28-32` 静态 import，缺了 `build:unpack` 会报错；只用自己模型要改 `Model.vue` 第 28–32 行 |
| `ear/models/modelscope/iic/` | paraformer ASR、fsmn VAD、ct-punc，目录名由 `ear/whisper_serve.py` 指定 |
| `tts/ref_audio/<角色>/` | 参考音频；后端优先 `004.wav`、`068.wav`、`072.wav`、`003.wav`，缺时取已有 WAV（公开用户无私有 v5 权重时，albion 也退回这里） |
| `ear/.venv/` | 耳朵专属 Python 3.10 环境（CPU 版 torch + funasr）；`uv sync --directory ear` 建 |
| `tts/stream/.venv/` | 轻量服务 venv（Python 3.12，`uv sync --directory tts/stream --frozen` 建）：`:9881` 桥与 `:9885` 流式网关默认使用（约 60 MB） |
| `tts/irodori-v5/.venv/` | Irodori v5 后端专属 Python 3.12 + CUDA 环境（`:9889` 默认引擎用；见下文「Irodori v5 环境与权重」） |
| `tts/GPT-sovits/runtime/` | 只给 GSV/Denia 用（Python 3.9.13）；耳朵改用 `ear/.venv`（uv），眼睛与 check_all 用系统 Python |
| `tts/irodori/.venv/` | 仅旧 v4.1 回退（`ALBION_TTS_ENGINE=v4`，Python 3.10.20 + torch 2.10.0+cu128）；默认安装不再创建 |
| Hugging Face 缓存 | checkpoint 所需 codec/tokenizer，可按上游源码下载或恢复离线缓存 |

`tts/stream/` 与 `ear/` 均提供 `pyproject.toml` 与 `uv.lock`，直接用 `tools/setup/setup_tts_env.ps1`（或 `uv sync --directory tts/stream --frozen` + 下文 v5 的 `uv sync`）即可按锁建好默认 TTS 服务与 v5 后端环境；旧 v4.1 的 `tts/irodori/` 安装命令只在显式走 `ALBION_TTS_ENGINE=v4` 回退时才需要。

```powershell
Set-Location D:\AI\Wife
powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_tts_env.ps1 -DryRun
powershell -NoProfile -ExecutionPolicy Bypass -File tools/setup/setup_tts_env.ps1
```

命令未在新机器执行，平台 wheel、驱动与网络还需验证。
environment JSON 是实际安装状态快照，不保证跨平台按全表 pip 安装成功。
STT 当前默认 CPU paraformer，由 `ear/` 独立的 uv 项目管理（Python 3.10 + CPU 版 torch + funasr 等），配三套模型。
备用 GPT-SoVITS 的完整第三方目录/权重没有随 Git 保存；使用 Denia 时再按其安装文档恢复。

## Irodori v5 环境与权重

**当前默认引擎为 `v5`**（`ALBION_TTS_ENGINE=v5`，空值 / `irodori` / 未知值均按 `v5`；`gsv` 为 Denia 中文后端；仅显式写 `v4` 才走旧 v4.1 回退分支）。Irodori v5 放在独立目录 `tts/irodori-v5/`（整目录在 `.gitignore` 中忽略，不入本仓库），自带 `.git`、`.venv`、基础权重与训练输出；9889 服务复用 `tts/irodori/irodori_serve.py`，默认由 `tts/irodori/start_backend.bat` 自动使用 `tts/irodori-v5/.venv` 启动，并经 `tts/irodori/engine_v5.py` 调用 v5 合成腿；`:9881` 桥与 `:9885` 流式网关则使用轻量服务 venv `tts/stream/.venv`（Python 3.12，`uv sync --directory tts/stream --frozen`）。

- 上游仓库：`https://github.com/Aratako/Irodori-TTS`
- 本机当前提交：`7b511d3b3dda66a0e66b50e7c20a8e6b4229c8a1`（`7b511d3`）
- 本机 `tts/irodori-v5/.venv/` 实测版本：Python `3.12.13`（上游 `.python-version` 为 `3.12`、`pyproject.toml` 要求 `>=3.12`），`torch 2.10.0+cu128`（`torchaudio 2.10.0+cu128`、CUDA `12.8`）
- 9889 服务实际 import 的第三方包（`.venv` 实测版本）：`torch==2.10.0+cu128`、`fastapi==0.129.2`、`uvicorn==0.41.0`、`soundfile==0.13.1`、`numpy==2.3.5`。其中 `fastapi` 与 `uvicorn` 已由 `tts/irodori-v5/uv.lock`（经 `gradio==6.6.0`）锁定，`soundfile` 与 `numpy` 为 `pyproject.toml` 直接依赖，`uv sync --frozen --extra cu128 --no-install-package silentcipher` 会一并装齐；该 `.venv` 未预装 `pip`，如需单独补装则用 `uv pip install --python .\.venv\Scripts\python.exe fastapi==0.129.2 uvicorn==0.41.0`。

```powershell
git clone https://github.com/Aratako/Irodori-TTS.git D:\AI\Wife\tts\irodori-v5
Set-Location D:\AI\Wife\tts\irodori-v5
git checkout 7b511d3b3dda66a0e66b50e7c20a8e6b4229c8a1
uv sync --frozen --extra cu128 --no-install-package silentcipher
```

**不加水印**：本项目合成音频只在本机与私有仓库使用，不公开，所以 **v5 不装 SilentCipher**（上游 `irodori_tts/watermark.py` 把该包当可选依赖，缺包时自动跳过水印，日志打一句 "generated audio will not be watermarked"）。上游 `uv.lock` 仍列着 `silentcipher`，因此 `uv sync` 必须带 `--no-install-package silentcipher`（`tools/setup/setup_tts_env.ps1` 已固定带这个参数）；已建好的环境里卸掉它用 `uv pip uninstall --python tts\irodori-v5\.venv\Scripts\python.exe silentcipher`，别整个重 sync。显式回退的 v4.1（`ALBION_TTS_ENGINE=v4`，`tts/irodori/.venv` 里仍装着 silentcipher）由 `IRODORI_WATERMARK=0` 关掉水印（`tts/irodori/irodori_tts/inference_runtime.py:1513`；写进 `config/local.env`，见 `config/local.env.example`）。

基础 checkpoint 与 Hugging Face 运行时资产（`tts/irodori-v5/checkpoints/v5-Small/` 按上游 README 来自 Hugging Face [`Aratako/Irodori-TTS-v5-Small`](https://huggingface.co/Aratako/Irodori-TTS-v5-Small)，本机 `.cache` 元信息记录其 HF 提交为 `041d283300abd513046421c706165700e0b2c1dd`）：

| 位置 | 内容 / 来源 | 字节数 | SHA256 |
|---|---|---:|---|
| `tts/irodori-v5/checkpoints/v5-Small/model.safetensors` | v5-Small 底模（`Aratako/Irodori-TTS-v5-Small`） | 4,747,968,826 | `2f586748437a555f8d319b4c9b80c17563a50542715a6565ac351022c35ba718` |
| `tts/irodori-v5/checkpoints/v5-Small/tokenizer/tokenizer_config.json` | 底模分词器配置 | 928 | `f099107fde98d0c2d77a759f0f0212ae941ae2c55251be1f95147e0d0a9dc877` |
| `tts/irodori-v5/checkpoints/v5-Small/tokenizer/tokenizer.json` | 底模分词器词表 | 6,721,090 | `49db3a9c8fd42d33e573900414a3533867ba50119853cea8efeca9c451b2d785` |
| `tts/irodori-v5/checkpoints/v5-Small/README.md` | 模型卡片 | 24,314 | `f1eda1c73812d5116e28f0fc3d8ef7a52a64c9d6d931cb8a3919e8b74dbd69d4` |
| Hugging Face 缓存（`Aratako/Semantic-DACVAE-Japanese-32dim`） | `weights.pth`（DACVAE 编解码器，必需；`irodori_tts/codec.py` 首次运行自动缓存） | 429,620,065 | — |
| Hugging Face 缓存（`sony/silentcipher`） | 隐形水印模型（**本项目不用**：v5 不装 silentcipher，见上「不加水印」；只有旧 v4.1 装了该包且未设 `IRODORI_WATERMARK=0` 时才会下载缓存） | — | — |

可用 `hf download Aratako/Irodori-TTS-v5-Small --local-dir D:\AI\Wife\tts\irodori-v5\checkpoints\v5-Small` 拉取底模与分词器并核对上表 SHA256。

阿尔比恩 v5 自训权重（LoRA 第 100 步 + 说话人嵌入第 1250 步，不含底模、`trainer_state.pt`、训练数据及原声）发布在作者私有仓库 Release [`weights-v5-20261218`](https://github.com/mydosu/Albion-Companion-Wife/releases/tag/weights-v5-20261218)：

- Release 附件：`albion-v5-weights-20261218.zip`（`119,394,758` 字节，SHA256 `41ded66a64bedfd3a7ce9925a17f6fb46d1b237e30111f5c8e4828a67191f2b6`）
- 解压目标：`D:\AI\Wife\tts\irodori-v5\`（包内路径与 `engine_v5.py` / `config/local.env.example` 默认路径一一对应；其余船只仍使用 `tts/ref_audio/<角色>/` 参考音，不挂 LoRA）：

| 解压后路径（相对 `tts/irodori-v5/`） | 字节数 | SHA256 | 说明 |
|---|---:|---|---|
| `outputs/albion_lora/checkpoint_0000100/adapter_model.safetensors` | 130,519,770 | `5c9e18e17198197d00edb1b61cd87195236de932e2c57f2e426c2340c2181e14` | LoRA 适配器权重（第 100 步） |
| `outputs/albion_lora/checkpoint_0000100/adapter_config.json` | 1,202 | `5145b7af23a0495e2317ff05881eeeb41ee911be8d0d6d93de7a099e632acbad` | PEFT LoRA 配置 |
| `outputs/albion_lora/checkpoint_0000100/config.json` | 5,120 | `b187de5b7b2b09c6df6366fa2dee281871e0df641d7875ad4296cad3c7934c12` | 训练超参配置 |
| `outputs/albion_lora/checkpoint_0000100/irodori_lora_metadata.json` | 152 | `5f3bd63f0324626cb1a3c2e1f224422d9bcb62dc7a3460b39c19c1627ae31803` | 底模来源元信息 |
| `outputs/albion_lora/checkpoint_0000100/README.md` | 5,074 | `514a54fd4623edc63a2156865a2f5c32eb8a32a22caf57c2d08cbc1b70fe4c90` | PEFT 默认卡片 |
| `outputs/albion_si/checkpoint_0001250.speaker.safetensors` | 49,264 | `d1b1c9ecd574ee7860b0e25680da7c45c985d1367966b52a7be225e0c677d240` | Speaker Inversion 嵌入（第 1250 步） |

```powershell
gh release download weights-v5-20261218 -R mydosu/Albion-Companion-Wife -D D:\AI\Wife\.local\downloads\weights-v5
Expand-Archive -Path D:\AI\Wife\.local\downloads\weights-v5\albion-v5-weights-20261218.zip -DestinationPath D:\AI\Wife\tts\irodori-v5 -Force
```

> **公开仓库复现（无私有权重时）的实际行为**：
> 1. **底模必须有**：`tts/irodori-v5/checkpoints/v5-Small/model.safetensors`（与 `tokenizer/` 及 HF `Semantic-DACVAE-Japanese-32dim`）缺失时，9889 启动预热（`irodori_serve.py:330` → `engine_v5.py:263-285`）会直接报错退出，端口不会开始监听。
> 2. **只缺上述两份私有自训权重（`LoRA@100` / `embed@1250`）不会报错**：`engine_v5.resolve_assets()`（`tts/irodori/engine_v5.py:118-134`）每次为 `albion` 合成时都会检查文件/目录是否存在——`embed` 不存在则向日志打警告并**退回 `tts/ref_audio/albion/` 里的参考 WAV**（通过 `ref_wavs` 走零训练参考音声音克隆）；`lora` 不存在则打警告并**不挂 LoRA**、直接用 `v5-Small` 底模推理。
> 3. **连 `tts/ref_audio/albion/` 也没有 WAV 时**：`assets` 中 `embed=None`、`lora=None`、`refs=[]`，`request_kwargs()`（`engine_v5.py:143-170`）不传 `ref_embed`/`ref_wavs`/`lora_adapter`，底层 `InferenceRuntime` 仍不会报错，会使用全零占位说话人张量按 `style_caption` 与文本合成（无固定音色）。
> 4. 另：目前 `irodori_serve.py` 启动打印（`:318-320`）与 `/health`（`:249-255`）读的仍是旧 `ship_assets()`（查 `tts/irodori/outputs/`），是否命中 v5 自训权重以 `logs/irodori.log` 里的 `[irodori/v5]` 日志为准。

`config/local.env` 中与 v5 相关的配置项（均无密钥；除前两行开关外，其余不写即用代码默认定稿值）：

```ini
ALBION_TTS_ENGINE=v5
ALBION_VOICE_TAGS=1
# ALBION_IRODORI_V5=D:\AI\Wife\tts\irodori-v5
# ALBION_V5_CHECKPOINT=checkpoints/v5-Small/model.safetensors
# ALBION_V5_LORA=outputs/albion_lora/checkpoint_0000100
# ALBION_V5_EMBED=outputs/albion_si/checkpoint_0001250.speaker.safetensors
# ALBION_V5_CFG_TEXT=5
# ALBION_V5_CFG_TAG=5
# ALBION_V5_CFG_SPEAKER=5
# ALBION_V5_CFG_STYLE=5
# ALBION_V5_STEPS=40
# ALBION_V5_DURATION_SCALE=1.0
# ALBION_V5_CODEC_DEVICE=cuda
# ALBION_V5_CODEC_PRECISION=bf16
# ALBION_JA_SEG_MAX=
```

- **切换与切回**：默认就是 `ALBION_TTS_ENGINE=v5`、`ALBION_VOICE_TAGS=1`；如需临时切到 Denia 设为 `gsv`，或显式写 `ALBION_TTS_ENGINE=v4` 回退旧 v4.1（并把 `ALBION_VOICE_TAGS` 改为 `0` 或注释，待 v4.1 下线后移除）。改完后先停掉现有 9889 / 9881 / 9885 进程（及可能停在 `pause` 的外层 `cmd`），再按 `AGENTS.md` 规定的 WMI 无窗口方式重启这三项（禁止 `start /min` 或裸 `cmd`）：

```powershell
foreach ($item in @(
  @{ Bat = 'D:\AI\Wife\tts\irodori\start_backend.bat'; Log = 'D:\AI\Wife\logs\irodori.log' },
  @{ Bat = 'D:\AI\Wife\tts\irodori\start_bridge.bat';  Log = 'D:\AI\Wife\logs\tts_bridge.log' },
  @{ Bat = 'D:\AI\Wife\tts\stream\start_stream.bat';   Log = 'D:\AI\Wife\logs\stream.log' }
)) {
  $cmd = "powershell -WindowStyle Hidden -NoProfile -ExecutionPolicy Bypass -File D:\AI\Wife\launch\silent_run.ps1 -Bat `"$($item.Bat)`" -Log `"$($item.Log)`""
  Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd } | Out-Null
}
```

- **显存**：v5 整卡峰值约 `5.7–6.4 GB`（`engine_v5.py` 每句渲完会调用 `torch.cuda.empty_cache()` 还回缓存）。
- **验收**：
  - 查看 `logs/irodori.log` 确认启动日志出现：`[irodori] 引擎=v5（v5 目录 ...；ALBION_IRODORI_V5 可改）`、`[irodori] 引擎=v5 船: ...`、`[irodori/v5] 引擎=v5 模型常驻 ...` 及 `[irodori] 预热完成 ...`，且 `GET http://127.0.0.1:9889/health` 返回 `"engine": "v5"`。
  - 运行离线单测（不占显卡、不连外网）：

```powershell
Set-Location D:\AI\Wife
& .\tts\irodori-v5\.venv\Scripts\python.exe -B -m unittest tests.tts.test_v5_engine_switch
& .\tts\stream\.venv\Scripts\python.exe -B -m unittest tests.tts.test_v5_engine_switch tests.tts.test_voice_tags tests.tts.test_intimate_tags tests.tts.test_v5_tune_rules
```

## WSL 脑与私人配置

**2026-10-14 更正：WSL 上现在跑的是 Pi 版脑**（`/root/albion-pi/`，宿主 :8650），2026-10-07 起就是它；
Hermes 那份已从 WSL 删除。重建脑照 `brain/README.md`：把仓库 `brain/`
放成 `/root/albion-pi/`，恢复私人的 `agent/.env`、`agent/SOUL.md`、`agent/models.json` 里的号池 key、
`state/`（活动库与心事本），再 `bash start.sh`；验收 `bash accept.sh`。
她的 `browser` 工具用 Vercel Labs 的 `agent-browser`（原生 CLI + 后台守护进程），不是 `playwright-core`：

```bash
npm i -g agent-browser@0.43.0
```

`agent-browser` 默认要 `agent-browser install` 下载 Chrome for Testing，但本机到 CfT CDN 不通；
`agent-browser doctor` 会自动发现并复用 `~/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome`
（Playwright 那份），所以 **`~/.cache/ms-playwright` 不要删**，也不要指望 `agent-browser install` 能下下来。
profile 在 `/root/.albion-browser/profile`，session 是 `albion`，守护进程闲置一小时自己退出。
号池（grok2api `:8000`，画图/联网搜/看图转述都靠它）在 WSL `/root/grok-pool/` 用 `docker compose` 跑，开机由 `/etc/wsl.conf` 的 `[boot]` 调 `/usr/local/bin/grok-pool-boot.sh` → `grok-pool-up.sh` 拉起；这两个脚本只在 WSL、不入库。
重建时要装回 `/etc/cron.d/albion-pool-probe`（每 2 分钟探一次号池，断满 10 分钟喊 Discord），做法见 `brain/README.md` 的「号池探活」一节。
`[boot]` 环境没有 PATH，`grok-pool-up.sh` 开头必须 `export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin`，
否则 dockerd 报 `userland-proxy-path is not set` 起不来（2026-10-24 踩过）。
SQLite 从停止后的完整备份或 backup API 快照恢复，不能只复制正在写的主 db。
没有私人备份时只能从空 `state/` 起，源码仓不能恢复过去的身份/会话/记忆。
WSL 里她的技能与 Windows 主 Hermes 的技能树独立，不导入 Windows 通用技能树。
非敏感模型快照在 `config/rebuild/runtime.json`，不会自动覆盖 `agent/`；部署时核实实际配置。

**脑用哪个模型（2026-10-30 起跟着 magpie 走）**：`bin/follow_settings.py` 每轮开跑前读 magpie 写给 pi 的默认设置
`/root/.pi/agent/settings.json`（`defaultProvider`/`defaultModel`，路径可用 `ALBION_FOLLOW_SETTINGS` 覆盖），
把该 provider 的整段从同目录 `models.json` 合并进 `/root/albion-pi/agent/models.json`（只动这一个键、原子写、LF），
再把实际在用的 `provider/model` 回写 `agent/settings.json` 的 `defaultProvider`/`defaultModel`。
于是在 magpie 的「Pi · WSL Ubuntu」里换模型就够了，脑下一轮跟上（RPC `set_model`，不行就换身子重开）；
`ALBION_PROVIDER`/`ALBION_MODEL` 仍最优先，读不到设置时兜底 `commandcode/deepseek/deepseek-v4-flash`。
`cli.sh` 读同一份 `settings.json` 的 `defaultProvider`/`defaultModel` 后显式传 `--model`（续 `--session-id` 时省略会沿用旧会话里记的模型），`delegate.ts` 带 `--no-session`、默认不传 `--model` 直接吃那份默认值；要单独换临时 export
`ALBION_CLI_MODEL` / `ALBION_DELEGATE_MODEL`。合并时去掉模型级 `api`/`baseUrl` 覆盖、统一 provider 级
`openai-completions`：pi 自己发 OpenAI 形状的 payload（整理器 `albion-guard.ts` 自 2026-11-28 起不再发任何模型请求，
整句重说已删除，只做确定性整理）。
生产 `agent/models.json` 与仓库示例不同（私密 provider 与明文 key），部署时只追加/替换 magpie 这一个键。

**换模型清单（2026-11-15）**：每个部件在哪改、改完要不要重启。

| 部件 | 在哪改 | 要不要重启 |
|---|---|---|
| 脑 | magpie 的「Pi · WSL Ubuntu」 | 不用，下一轮跟上 |
| 可畏 | magpie + 可畏的 Hermes 配置 | 要重启她的网关 |
| TTS 翻译 / 字幕 | 默认跟着脑；要单独指定就在 `config/local.env` 填 `TTS_TRANSLATE_ROUTE_PROVIDER`/`TTS_TRANSLATE_ROUTE_MODEL`（两个都填才生效） | 要重启 9881 |
| OV 记忆抽取 | `ov.conf` 的对话模型 | 要重启 OpenViking |

翻译和字幕代码里默认是对冲（`ALBION_TRANSLATE_HEDGE_S` 默认 5 秒、`ALBION_CAPTION_HEDGE_S` 默认 1.5 秒，首腿慢于阈值就并行多发一条退路腿，多一份 token）；
`config/local.env.example` 和作者本机把两个值都设成 0 才是串行（首腿报错/空回/超过 `TTS_TRANSLATE_MAGPIE_TIMEOUT` 秒才换 Command Code 退路）。

**Hermes 退路已删除（2026-10-16）**：`integrations/hermes/`（gateway 补丁与 `albion-voice` 插件）、
`tests/hermes/`、`config/rebuild/hermes-environment.json`、根目录 `_启动脑WSL.ps1` 都从仓库撤掉了。
真要回到 Hermes，从 git 历史取：`git show 5f755e83:integrations/hermes/README.md`（引擎基线
`NousResearch/hermes-agent@afc3b7c6f397c6d21fd2c129ca17b18b544dd8dc`，profile `/root/.hermes/profiles/albion`），
私人 profile 在 WSL `/root/albion-pi/archive/hermes-profile-20261007/`。

Windows 翻译桥默认 `TTS_TRANSLATE_BACKEND=codex`；这是历史分支名，普通与情绪翻译主路均为 Command Code，
不是直接调用 Codex CLI，也不要求 `TTS_TRANSLATE_KEY`。主路沿用现有 Command Code 凭据来源：
`TTS_TRANSLATE_FALLBACK_KEY` / `TTS_TRANSLATE_FALLBACK_KEY2`，或已有本机密钥文件与 Hermes 私密配置。
Codex CLI 仅作最终退路；`CODEX_BIN` 指向的文件不存在时立即跳过、只提示一次，不起进程或设置失败冷却。
退路模型默认 `deepseek/deepseek-v4.1-flash`，可用 `TTS_TRANSLATE_FALLBACK_MODEL` 覆盖；`reflection/beam:free` 仅作手动备选。
**首腿跟着脑走（2026-10-30）**：桥先问脑的 `http://127.0.0.1:8650/health` 拿 `provider`/`model`（缓存 60 秒，
问不到用上次的），`magpie` → 打本机 `magpie` `http://127.0.0.1:3425/v1` 的 `/chat/completions`（`apiKey` 本地占位；
以前经 magpie 走 Gemini 压思考 `reasoning_effort: low` 实测一句 `2.4~2.8s`，不压是 `16s`；2026-11-15 脑换成
`agy-cli/gemini-3.8-flash` 后，翻译跟过去一句要 `10~13s`，因此可用 `TTS_TRANSLATE_ROUTE_PROVIDER`/`TTS_TRANSLATE_ROUTE_MODEL`
两个都填把翻译单独钉回 `magpie` + `commandcode/deepseek/deepseek-v4.1-flash`，同类 Command Code 线路关思考实测一句 `1.6~2.7s`）；
`commandcode` → 走上面的 Command Code 腿 + 那个模型。
DeepSeek 官方、Command Code、codex 三条退路顺序不变；`TTS_BRAIN_ROUTE=0` 可关掉首腿（离线测试用）。
直出日语的中文字幕开关也在 `config/local.env`（供 9885 流式网关使用）：`ALBION_CAPTION_ZH`（默认 1＝开）、
`ALBION_CAPTION_WAIT_S`（无音频段就地等字幕秒数，默认 3、0＝不等）、`ALBION_CAPTION_TIMEOUT`（`/v1/caption` 请求与收尾等待上限，默认 45 秒；详见 `config/local.env.example` 与 `教程/05-流式语音.md`）。
部署时清理上轮留下的 `TTS_TRANSLATE_BACKEND=api` 环境覆盖，或显式设为 `codex`；启动 bat 不再设置该变量。
只有显式选择 `api` 才需独立 key：进程环境 `TTS_TRANSLATE_KEY` 优先，否则从 `HERMES_ENV_FILE` 指向的本地
私密文件读取 `DEEPSEEK_API_KEY`（默认文件 `%USERPROFILE%\AppData\Local\hermes\.env`）。
该模式默认 `TTS_TRANSLATE_BASE=https://api.deepseek.com/v1`、`TTS_TRANSLATE_MODEL=deepseek-flash`；
启动器只在未定义时设置这两个值。当前机器未配置该模式所需 key，不应作为默认线路。
`config/local.env.example` 是 Windows 侧唯一配置模板：复制成 `config/local.env`（不入库）再改；
`launch/load_env.bat` 会在每个服务启动 bat 开头加载它（真环境变量优先，缺文件静默跳过）。

`launch/check_all.py` 从 WSL 的 `/root/albion-pi/agent/.env`（`API_SERVER_KEY`）读探活 key；Windows 侧旧 Albion `.env` 已不再读，两边不会自动同步。
新机器要核实此条件，不能因自检缺 key 把网关误判为宕机。
壳内 provider、key、布局与角色选项在 Electron 私人用户数据中，恢复备份或手动配置：
脑宿主 :8650（Pi 版）、流式 TTS :9885、STT :9882、采集端 :8790；鉴权值需与服务匹配，禁止写进仓库。

## 启动与验收

环境与配置全部准备好后，在新部署执行；现有运行机器不要为了验收重复拉起服务。

```powershell
Set-Location D:\AI\Wife
New-Item -ItemType Directory -Path logs -Force
& '.\一键启动-dev.bat' show
& .\tts\stream\.venv\Scripts\python.exe -B -m unittest discover -s tests/tts -p 'test_*.py'
python tools/check_repository.py
python tools/restore_weights.py
python launch\check_all.py 0
```

还要实测：壳显示角色、中文输入/回复、STT、日语发声与切句播放、眼睛、摆件、WSL profile 隔离。
单元测试、端口可连或哈希一致不能代替端到端验收。
本轮验证及未验证项见 `docs/history/ORGANIZATION_REPORT.md`。
