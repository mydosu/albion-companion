# -*- coding: utf-8 -*-
"""Irodori 语音引擎选择（2026-12-18 v4.1 下线后只剩 v5；gsv 归 :9880）。

一个环境变量 `ALBION_TTS_ENGINE`，三种服务（9889 后端 / 9881 桥 / 9885 网关）读同一份
`config/local.env`：

    v5（默认，含空值 / irodori / 未知值）= Irodori v5（9889 用 v5 的 venv 跑同一份程序）
    gsv                                 = Denia 中文后端（:9880）；9889 进程不认，按 v5 跑并打一行日志

`v4` 分支已下线移除：写 `v4` 与其它不认识的值一样按 `v5` 跑，并由调用方打一行提示（不报错）。
这里只做「读环境 → 名字」，不 import 任何模型代码、不读权重。
"""
import os

ENGINE_ENV = "ALBION_TTS_ENGINE"
# 认得的原始值 → 归一化后的引擎名（v4 已下线，不再列入 KNOWN）
_ALIASES = {"": "v5", "irodori": "v5", "v5": "v5"}
# 在这个模块的语义里算「合法的写法」（gsv 属于另一个后端，不在这里）
KNOWN = ("", "irodori", "v5")


def engine_raw(environ=None):
    """环境里写的原始值（小写、去空白）；没写 = 空串。"""
    env = os.environ if environ is None else environ
    return str(env.get(ENGINE_ENV, "") or "").strip().lower()


def engine_name(environ=None):
    """固定返回 `"v5"`（v4 已下线；gsv 由网关和启动器分流）。"""
    return _ALIASES.get(engine_raw(environ), "v5")


def engine_known(environ=None):
    """这个值是不是本模块认得的写法（不认识或已下线的 v4 时调用方要打一行提示再按 v5 走）。"""
    return engine_raw(environ) in KNOWN
