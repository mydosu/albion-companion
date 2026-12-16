# -*- coding: utf-8 -*-
"""Irodori 语音引擎版本开关（2026-12-17）：v4.1（默认）或 v5。

一个环境变量 `ALBION_TTS_ENGINE`，三种服务（9889 后端 / 9881 桥 / 9885 网关）读同一份
`config/local.env`，所以改一处三边就一起切：

    irodori（默认）或 v4 = Irodori v4.1（行为与加这个开关之前逐字节相同）
    v5                   = Irodori v5（9889 用 v5 的 venv 跑同一份程序，只换合成腿）
    gsv                  = Denia 中文后端（:9880）；9889 进程不认，按 v4.1 跑并打一行日志

其余（拼错、空、别的词）一律按 v4，由调用方打一行日志（库函数本身不打印，测试才好测）。
这里只做「读环境 → 名字」，不 import 任何模型代码、不读权重。
"""
import os

ENGINE_ENV = "ALBION_TTS_ENGINE"
# 认得的原始值 → 归一化后的引擎名
_ALIASES = {"": "v4", "irodori": "v4", "v4": "v4", "v5": "v5"}
# 在这个模块的语义里算「合法的写法」（gsv 属于另一个后端，不在这里）
KNOWN = ("", "irodori", "v4", "v5")


def engine_raw(environ=None):
    """环境里写的原始值（小写、去空白）；没写 = 空串。"""
    env = os.environ if environ is None else environ
    return str(env.get(ENGINE_ENV, "") or "").strip().lower()


def engine_name(environ=None):
    """`"v4"` 或 `"v5"`；不认识的值（含 gsv）按 v4。"""
    return _ALIASES.get(engine_raw(environ), "v4")


def engine_known(environ=None):
    """这个值是不是本模块认得的写法（不认识时调用方要打一行日志再按 v4 走）。"""
    return engine_raw(environ) in KNOWN
