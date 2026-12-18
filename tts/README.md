# 阿尔比恩语音链路

2026-10-22：stream 启动器显式固定 `ALBION_PLAN_VERSION=4`，T1 只核实并对齐文档，未切 v6。
准备桥按源句并行翻译，全局最多 2 句；结果保持原序，空译重试一次仍失败则明确失败。
首单元取出即预取，下一单元在当前准备完成后预取并与渲染重叠；现有超时预算保持不变。
stream 运维日志带日期时区；正文只记录长度和 SHA256。
桥的 `_breq.log`、`_translate_err.log` 写入仓库根 `logs/tts/`，各按 1 MiB、3 份备份轮转；新记录不写原文/译文/上游错误正文。
旧日志及其轮转备份可能仍有历史正文，保持原位，不改写已有记录。

本目录由仓库根统一管理；不要按旧文档在子目录里 checkout 分支或另推子仓。

| 目录 | 当前职责 |
|---|---|
| `irodori/` | 后端 :9889（默认 `v5` 调 `../irodori-v5/.venv`，显式 `v4` 才回退旧 `.venv`）、准备/翻译桥 :9881（跑在 `../stream/.venv`）、情感规划/渲染与历史训练工具 |
| `stream/` | 壳使用的 unspeech 流式网关 :9885 与轻量服务 `.venv`（Python 3.12，供 :9881 / :9885 共用） |
| `irodori-v5/` | Irodori-TTS v5 上游克隆 + v5-Small 底模/自训权重 + Python 3.12 `.venv`（整目录忽略，不入库） |
| `gsv/` | GPT-SoVITS（中文角色 Denia）**适配层**：launch、推理配置、README；上游代码与权重不在仓库 |
| `ref_audio/` | 各船参考音与 Denia 参考音（站点级资产，**不入库**，见 `.gitignore`） |
| `persona/` | 角色素材（本机素材，不入库），不等同于 WSL 生产 SOUL |
| `GPT-sovits/` | GPT-SoVITS **安装目录**（上游代码 + runtime + 权重），整目录忽略；路径由 `config/local.env` 的 `ALBION_GSV_ROOT` 指定 |

独立测试在根 `tests/tts/`，A/B 在 `tests/tts/eval/`；旧 bak/rollback
在根 `backup/code/20261002/tts/`。`bridge_v2.py`、`serve_v2.py` 仍属于生产。
现有临时区和在写日志保持忽略，见根文件分类文档。

在仓库根、环境准备好后执行：

```powershell
& .\tts\irodori\start_backend.bat
& .\tts\irodori\start_bridge.bat
& .\tts\stream\start_stream.bat
& .\tts\stream\.venv\Scripts\python.exe -B -m unittest discover -s tests/tts -p 'test_*.py'
```

权重、语料、音频、环境、日志不入 Git。
完整关系及重建见根 `docs/PROJECT_MAP.md`、`docs/REBUILD.md`。

2026-10-16 只读核对的生产基线：TTS 在 **Windows**，WSL 的 `/root/albion-pi/`
是脑服务。9885 `/health` 报告 `plan_version=4`、`emotion_mode=v3`、
`emotion_policy=cascade`、`unit_budget=110`、`render_timeout=90`；`v3` 是情绪模式名，
不表示计划版本为 3。仓库跟踪 TTS 文件与生产目录源码忽略 CRLF 后一致。

后端 `/tts`、`/tts_stream`、`/v2/render` 共用单 GPU 队列；`serve_v2.py`、
`bridge_v2.py` 是当前接线，版本化端点与 v3/v5/v6 兼容分支继续由既有离线测试覆盖。
预热只在启动监听前执行，用同一份规划与推理参数，临时 WAV 在退出时清理。
旧合成端点使用完整船表：修正了接线只传默认 `albion`、导致其他合法音色被回落为
`albion` 的问题；未知音色仍按原契约回落默认船。

离线测试不启动生产服务、不合成真实语音、不调用翻译 API。工作树不含 checkpoint 时，
`test_emotion_shared_core.py` 的两个真实资产测试会跳过；其他测试使用固定材料或替身。
`test_codex_translation_timeout.py` 会创建一个短命本地 Python 子进程验证静默管道超时，
测试结束会终止并回收该进程。
