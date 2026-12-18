# albion-companion

阿尔比恩桌宠 —— 桌面壳、语音链路、运行侧脚本与文档，合并到一个仓库。

想自己搭一个类似的 AI 陪伴：

- **人看**：[教程](教程/README.md)，讲方法和踩过的坑，按复现顺序编号，可以只看卡住的那篇。
- **让 agent 复现**：让你的 coding agent 读 [`教程/00-复现向导.md`](教程/00-复现向导.md)，它按阶段一步步做、每阶段有验收命令，遇到必须由你提供的东西会停下问你。

仓库里没有角色模型、配音、自训权重和人设；本机地址、Key 写在不进 Git 的配置里，外壳的见 `shell/apps/stage-tamagotchi/.env.example`。

维护入口：[项目脉络](docs/PROJECT_MAP.md) · [文件分类](docs/FILE_LAYOUT.md) ·
[从仓库重建](docs/REBUILD.md) · [使用说明](使用说明.md) · [测试命令](tests/README.md) · [agent 规则](AGENTS.md)。
私人 profile、记忆和外部模型不随 Git 恢复，重建前先读资产清单与私人备份要求。

## 快速开始

从零搭建整套环境推荐先使用自动化安装脚本：

```powershell
# 演练检查（不下载、不写文件，确认系统工具链与环境）
.\一键安装.bat -DryRun

# 一键安装环境（依次处理 preflight、stt、tts、brain、templates）
.\一键安装.bat -WslUser root
```

- 脚本参数（`-Only`、`-Skip`、`-Distro` 等）与说明见 [tools/setup/README.md](tools/setup/README.md)。
- 详细的分阶段搭建流程、手工退路与逐项验收命令见 [`教程/00-复现向导.md`](教程/00-复现向导.md)。
- 环境准备好并补齐模型包、大模型 Key 和人设后，日常启动直接双击 `一键启动.bat`。

## 我的硬件配置

阿尔比恩的服务几乎全在一台笔记本上跑；另有一台日常用的台式机只负责「让她看我的屏幕」，一台带老显卡的机器只负责摄像头那一路的视觉模型。以下是 2026-10-31 的实测。

| | 本机（阿尔比恩住的笔记本） | 主力机（我日常用的台式机） | 视觉机（局域网里另一台） |
|---|---|---|---|
| CPU | Intel Core Ultra 5 225H，14 核 14 线程 | AMD Ryzen 7 9700X，8 核 16 线程 | Intel i5-9400F |
| 内存 | 32 GB | 32 GB | 16 GB |
| 显卡 | NVIDIA RTX 5060 Laptop 8 GB（驱动 610.88，CUDA 13.3）+ Intel Arc 130T 核显 | NVIDIA RTX 5070 12 GB | NVIDIA GTX 1660 Ti 6 GB |
| 存储 | 1 TB NVMe | — | — |
| 系统 | Windows 11 家庭版 26200 + WSL2 Ubuntu | Windows 11 专业版 | 跑 Docker |
| 屏幕 | 3072×1920 | 2560×1440 | — |
| 外设 | USB 摄像头「FHD Camera」、麦克风 Razer Kraken V3 | — | — |
| 角色 | 跑几乎全部服务，也是声音训练的机器 | 只跑采集端，不跑计算 | Docker 里 llama.cpp 跑 Qwen3-VL 4B |

WSL2 的配置：`networkingMode=mirrored`，无 CPU/内存上限，WSL 内可用约 15.4 GB。声音训练也在这块 8 GB 的笔记本显卡上做（LoRA 训练整卡峰值 5.4–6.3 GB，训练前要先关 TTS 后端）；摄像头那一路的本地视觉模型，6 GB 显存的老卡就够。更详细的最低配置建议（含推断部分）见复现向导的「硬件要求」。

## 哪台机器跑什么

| 机器 | 服务 | 端口 | 占用 |
|---|---|---|---|
| 本机 | 桌面壳 `airi.exe`（CDP 调试口） | 9335 | GPU 约 331 MB |
| 本机（WSL） | 脑：Pi 宿主 | 8650 | CPU |
| 本机 | Irodori TTS 后端（日语特化，默认 `v5`；与 Denia 二选一，`ALBION_TTS_ENGINE`） | 9889 | GPU 约 5.7–6.4 GB（v5 峰值） |
| 本机 | Denia TTS 后端（GPT-SoVITS 中文角色；二选一） | 9880 | GPU（`ALBION_GSV_DEVICE`，可 cpu） |
| 本机 | TTS 桥（翻译 + OpenAI 兼容语音接口） | 9881 | CPU |
| 本机 | 流式 TTS 网关 | 9885 | CPU |
| 本机 | 语音识别 `whisper_serve`（paraformer） | 9882 | CPU |
| 本机 | OpenViking 记忆服务 | 1933 | CPU，约 273 MB 内存 |
| 本机 | 采集端（只绑 127.0.0.1） | 8790 | CPU |
| 本机 | 状态挂件 | 47654（单实例锁） | CPU |
| 本机（WSL） | 脑的模型出网代理：grok 号池、Magpie、Command Code 代理 | 8000、3425、8798 | CPU |
| 主力机 | 采集端（绑 Tailscale 和局域网） | 8790 | 不跑计算 |
| 视觉机 | llama.cpp + Qwen3-VL 4B（只给摄像头那一路） | 8080 | GPU |

本机显存日常总占用约 3.8 / 8 GB（含 OBS 等非项目进程）。

外部依赖：脑的模型通过本地代理出网（类型是 Magpie、Command Code、grok 号池），TTS 翻译跟着脑的模型走、退路是 Command Code；跨机取图和视觉机走局域网优先、Tailscale 备用。选模型的话见[教程：开始之前：先选模型](教程/README.md#开始之前先选模型)。

## 结构

| 目录 | 内容 |
|---|---|
| `shell/` | AIRI 桌面壳（本地 fork）：Spine 3.8 与 Live2D 两条展示链路、托盘与布局持久化 |
| `ear/`、`eyes/`、`widget/` | 运行侧：耳朵 STT、眼睛采集端、状态挂件（各自的模型与依赖清单在旁边） |
| `tts/irodori/` | Irodori TTS 后端服务与桥源码（`:9889` / `:9881`），默认 `v5` 跑在同级 `tts/irodori-v5/.venv`，桥跑在 `tts/stream/.venv` |
| `tts/gsv/` | GPT-SoVITS 适配层（Denia 启动器与推理配置） |
| `tts/stream/` | 流式切句服务（`:9885`）与轻量服务 Python 3.12 环境（`.venv` 供 `:9881` / `:9885` 共用） |
| `memory/` | OpenViking 记忆链守护/观测/恢复脚本与配置模板 |
| `教程/` | 面向他人的搭建教程：踩坑笔记 01–11，加给 agent 读的复现向导 `00-复现向导.md` |
| `docs/` | 设计记录：TTS 全流程、ASR 路径清单、打包与语音服务；已失效的旧设计与纪要在 `docs/history/` |
| `tests/` | 独立测试、探针、固定材料；产物在忽略的 `tests/output/` |
| `tools/` | 仓库检查、权重恢复、WSL 脑同步核对等维护工具 |
| `config/rebuild/` | 无凭据的环境版本、权重路径/哈希及 LoRA 配置 |
| `brain/` | WSL 里她的脑（Pi 版，生产在 `/root/albion-pi/`）的源码快照与自检 |
| `archive/` | 历史存档规则；旧一次性脚本已删除（回看用 git 历史），不再作为入口或参考实现 |
| `backup/` | 本机回档与私密归档，不入 Git |

根目录只留四个入口：`一键启动.bat`（日常用，构建版壳，无窗口）、`一键启动-dev.bat`（改壳代码用，
加 `show` 给每个服务开控制台）、`一键关闭.bat`、`一键安装.bat`。四个入口都是一两行转发，真正的
启动实现在 `launch\start_all.bat`（自检 `launch\check_all.py`，隐藏启动 `launch\silent_run.ps1`）；
本机环境变量写在 `config\local.env`（模板 `config\local.env.example`，不入库）。

## 起法

```
双击 一键启动.bat
```

已经在跑的服务按端口判断自动跳过；各服务的端口与自检项见 [使用说明](使用说明.md)。
从零搭一套见 [复现向导](教程/00-复现向导.md)。

## 权重

本仓自己训练的产物不公开，分别存放在作者私有仓库 `mydosu/Albion-Companion-Wife` 的 Releases：
- **当前默认 v5**：`weights-v5-20261218`（阿尔比恩 LoRA@100 + 说话人嵌入@1250；公开复现缺这两项时会退回 `tts/ref_audio/albion/` 参考音、不挂 LoRA，详见 [docs/REBUILD.md](docs/REBUILD.md)）。
- **旧 v4.1 归档**：`weights-v1`（33 个文件、约 1.48 GB，`tools/restore_weights.py` 按 `config/rebuild/assets.json` 校验恢复）。

第三方基础模型（如 `Aratako/Irodori-TTS-v5-Small`）、角色模型资产**不在本仓**，请从各自来源获取。

## 许可

`shell/` 与 `tts/irodori/` 各自继承上游项目的历史与许可，见对应目录内的 LICENSE；
本仓其余部分为本项目自有的运行脚本与文档。
