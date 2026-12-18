// 阿尔比恩桌宠 · 本机语音模块（模块A）随壳自启
//
// 壳起来时顺手把本机服务拉起来（端口已在跑就跳过 → 和用户自己双击的 bat 幂等共存）：
//   :9881 TTS 桥（含中文→日语翻译层，跑在 tts/stream/.venv）   :9882 耳朵（paraformer-zh）
//   :9889 Irodori 后端（5 船 TTS；默认 v5 用 tts/irodori-v5/.venv，显式 v4 用 tts/irodori/.venv，
//         gsv 模式不拉它 —— 中文 Denia :9880 由 launch/start_all.bat 或 tts/gsv/start_denia.bat 负责）
// 退出时只杀「本进程拉起来的」那些，用户在别的窗口里跑的实例一律不碰。
//
// 路径可用环境变量覆盖（打包时要用）：ALBION_IRODORI_DIR / ALBION_IRODORI_V5 / ALBION_STREAM_DIR / ALBION_EAR_DIR / ALBION_SIDECARS=0 关掉整套。

import type { ChildProcess } from 'node:child_process'

import process from 'node:process'

import { spawn } from 'node:child_process'
import { closeSync, existsSync, mkdirSync, openSync, readFileSync, renameSync, statSync, writeFileSync, writeSync } from 'node:fs'
import { connect } from 'node:net'
import { dirname, join } from 'node:path'

import { app } from 'electron'

interface Sidecar {
  name: string
  port: number
  exe: string
  args: string[]
  cwd: string
  env?: Record<string, string>
}

/**
 * 目录解析顺序（先到先用）：
 *   1. 环境变量 ALBION_IRODORI_DIR / ALBION_EAR_DIR / ALBION_GSV_PYTHON
 *   2. 用户设置文件 <userData>/albion-sidecars.json（托盘「语音服务 → 打开配置文件」）
 *   3. 打包约定：<安装目录>/resources/sidecars/{irodori,ear}（绿色包把模型放这儿）
 *   4. 开发机默认路径
 * 模型体积太大（Irodori 12G + 耳朵 4G + runtime 7G）没法塞进安装包，所以走「约定目录 + 可配」。
 */
export interface SidecarDirs {
  irodoriDir: string
  irodoriV5Dir: string
  streamDir: string
  earDir: string
  pythonExe: string
}

export function sidecarConfigPath(): string {
  return join(app.getPath('userData'), 'albion-sidecars.json')
}

export function readSidecarConfig(): Partial<SidecarDirs> {
  try {
    return JSON.parse(readFileSync(sidecarConfigPath(), 'utf8'))
  }
  catch {
    return {}
  }
}

export function writeSidecarConfig(patch: Partial<SidecarDirs>): string {
  const merged = { ...readSidecarConfig(), ...patch }
  const p = sidecarConfigPath()
  mkdirSync(dirname(p), { recursive: true })
  writeFileSync(p, JSON.stringify(merged, null, 2), 'utf8')
  return p
}

function bundledRoot(): string | undefined {
  if (!app.isPackaged)
    return undefined
  const root = join(process.resourcesPath, 'sidecars')
  return existsSync(root) ? root : undefined
}

/** 仓库根。开发：app.getAppPath() = <repo>/shell/apps/stage-tamagotchi；构建版：exe 在 <repo>/shell/apps/stage-tamagotchi/dist/win-unpacked/。 */
function repoRoot(): string {
  return app.isPackaged
    ? join(dirname(process.execPath), '..', '..', '..', '..', '..')
    : join(app.getAppPath(), '..', '..', '..')
}

/**
 * 读仓库根 `config/local.env` 里的一个值（和 `launch/load_env.bat` 同一套语义：
 * 一行一个 KEY=VALUE、空行与 `#` 注释跳过、按第一个 `=` 切、真环境变量优先）。
 * 文件不存在/读不了就当没配，返回 undefined。
 */
function readLocalEnv(key: string): string | undefined {
  try {
    const text = readFileSync(join(repoRoot(), 'config', 'local.env'), 'utf8')
    for (const line of text.split(/\r?\n/)) {
      if (!line || line.startsWith('#'))
        continue
      const i = line.indexOf('=')
      if (i > 0 && line.slice(0, i).trim() === key)
        return line.slice(i + 1).trim()
    }
  }
  catch {}
  return undefined
}

/** TTS 引擎：v5（默认，含空值/irodori/未知值）、显式 v4（v4.1 回退）或 gsv（Denia :9880）。 */
export function ttsEngine(): 'v5' | 'v4' | 'gsv' {
  const raw = (process.env.ALBION_TTS_ENGINE ?? readLocalEnv('ALBION_TTS_ENGINE') ?? 'v5').trim().toLowerCase()
  if (raw === 'gsv')
    return 'gsv'
  if (raw === 'v4')
    return 'v4'
  return 'v5'
}

export function sidecarDirs(): SidecarDirs {
  const cfg = readSidecarConfig()
  const bundled = bundledRoot()
  const earDir = process.env.ALBION_EAR_DIR || cfg.earDir
    || (bundled && existsSync(join(bundled, 'ear')) ? join(bundled, 'ear') : join(repoRoot(), 'ear'))
  return {
    irodoriDir: process.env.ALBION_IRODORI_DIR || cfg.irodoriDir
      || (bundled && existsSync(join(bundled, 'irodori')) ? join(bundled, 'irodori') : join(repoRoot(), 'tts', 'irodori')),
    irodoriV5Dir: process.env.ALBION_IRODORI_V5 || cfg.irodoriV5Dir
      || (bundled && existsSync(join(bundled, 'irodori-v5')) ? join(bundled, 'irodori-v5') : join(repoRoot(), 'tts', 'irodori-v5')),
    streamDir: process.env.ALBION_STREAM_DIR || cfg.streamDir
      || (bundled && existsSync(join(bundled, 'stream')) ? join(bundled, 'stream') : join(repoRoot(), 'tts', 'stream')),
    earDir,
    // 耳朵用自己的 uv 环境（CPU 版 torch + funasr，见 ear/pyproject.toml），不再借 GSV 的 runtime
    pythonExe: process.env.ALBION_EAR_PYTHON || process.env.ALBION_GSV_PYTHON || cfg.pythonExe
      || join(earDir, '.venv', 'Scripts', 'python.exe'),
  }
}

function sidecars(): Sidecar[] {
  const { irodoriDir: IRODORI_DIR, irodoriV5Dir: IRODORI_V5_DIR, streamDir: STREAM_DIR, earDir: EAR_DIR, pythonExe: GSV_PY } = sidecarDirs()
  const engine = ttsEngine()
  const list: Sidecar[] = []
  // TTS 二选一：gsv 模式只拉桥（Denia :9880 由 launch/start_all.bat 或 tts/gsv/start_denia.bat 负责），
  // 不再顺手拉起 Irodori —— 否则两个后端会同时吃显存。
  if (engine !== 'gsv') {
    list.push({
      name: engine === 'v4' ? 'Irodori v4 后端' : 'Irodori v5 后端',
      port: 9889,
      exe: engine === 'v4'
        ? join(IRODORI_DIR, '.venv', 'Scripts', 'python.exe')
        : join(IRODORI_V5_DIR, '.venv', 'Scripts', 'python.exe'),
      args: ['-u', 'irodori_serve.py'],
      cwd: IRODORI_DIR,
    })
  }
  list.push(
    {
      name: 'TTS 桥',
      port: 9881,
      exe: join(STREAM_DIR, '.venv', 'Scripts', 'python.exe'),
      args: ['-u', 'bridge.py'],
      cwd: IRODORI_DIR,
    },
    {
      name: '耳朵',
      port: 9882,
      exe: GSV_PY,
      args: ['whisper_serve.py'],
      cwd: EAR_DIR,
      env: {
        ALBION_STT_ENGINE: process.env.ALBION_STT_ENGINE || 'paraformer',
        ALBION_FUNASR_ROOT: `${EAR_DIR}/models/modelscope/iic`,
        ALBION_STT_PORT: '9882',
      },
    },
  )
  return list
}

function portOpen(port: number, timeoutMs = 400): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = connect({ host: '127.0.0.1', port })
    const done = (ok: boolean) => {
      socket.removeAllListeners()
      socket.destroy()
      resolve(ok)
    }
    socket.setTimeout(timeoutMs)
    socket.once('connect', () => done(true))
    socket.once('timeout', () => done(false))
    socket.once('error', () => done(false))
  })
}

const spawned: ChildProcess[] = []

/** 单个 sidecar 日志超过这个大小时，启动前先挪成 .old（只留一代），日志总量有上限 */
const SIDECAR_LOG_MAX_BYTES = 5 * 1024 * 1024

/**
 * 给 sidecar 的 stdout/stderr 开一个日志文件：<userData 旁的 logs>/sidecars/<端口>.log，追加写。
 * 排障用（TTS/STT 起不来时看它报了什么）。放 Electron 的 logs 目录，不写进安装/打包目录。
 * 只记子进程自己的输出；环境变量和配置不往里写。开不了文件就退回不记录，不影响启动。
 */
function openSidecarLog(s: Sidecar, log: Console): number | undefined {
  try {
    const dir = join(app.getPath('logs'), 'sidecars')
    mkdirSync(dir, { recursive: true })
    const file = join(dir, `${s.port}.log`)
    try {
      if (existsSync(file) && statSync(file).size > SIDECAR_LOG_MAX_BYTES)
        renameSync(file, `${file}.old`)
    }
    catch {
      // 旧实例（壳被硬杀后留下的）还占着文件时挪不动；这次接着追加，下次再挪
    }
    const fd = openSync(file, 'a')
    writeSync(fd, `\n===== ${new Date().toISOString()} 启动 ${s.name}（:${s.port}）=====\n`)
    return fd
  }
  catch (err) {
    log.warn(`[albion-sidecars] ${s.name} 日志文件打不开，不记录输出：${err}`)
    return undefined
  }
}

export async function startAlbionSidecars(log: Console = console): Promise<void> {
  if (process.env.ALBION_SIDECARS === '0')
    return

  if (ttsEngine() === 'gsv')
    log.info('[albion-sidecars] TTS 引擎 gsv：不拉 Irodori（Denia :9880 由 launch/start_all.bat 或 tts/gsv/start_denia.bat 拉起）')

  for (const s of sidecars()) {
    if (await portOpen(s.port)) {
      log.info(`[albion-sidecars] ${s.name} 已在跑（:${s.port}），跳过`)
      continue
    }
    if (!existsSync(s.exe)) {
      log.warn(`[albion-sidecars] ${s.name} 起不来：找不到解释器 ${s.exe}（可用 ALBION_IRODORI_DIR / ALBION_EAR_DIR 覆盖）`)
      continue
    }
    const logFd = openSidecarLog(s, log)
    try {
      const child = spawn(s.exe, s.args, {
        cwd: s.cwd,
        env: { ...process.env, ...s.env },
        windowsHide: true,
        stdio: logFd === undefined ? 'ignore' : ['ignore', logFd, logFd],
      })
      child.on('exit', code => log.info(`[albion-sidecars] ${s.name} 退出 code=${code}`))
      spawned.push(child)
      log.info(`[albion-sidecars] 启动 ${s.name}（:${s.port}）pid=${child.pid}`)
    }
    catch (err) {
      log.warn(`[albion-sidecars] ${s.name} 启动失败：${err}`)
    }
    finally {
      // 子进程拿到的是复制出去的句柄；父进程这份用完就关，不然壳里每拉起一次就漏一个句柄
      if (logFd !== undefined)
        closeSync(logFd)
    }
  }
}

/** 三个服务的在跑状态（端口在听就算就绪）——给托盘菜单显示用 */
export async function sidecarStatus(): Promise<Array<{ name: string, port: number, up: boolean }>> {
  const out: Array<{ name: string, port: number, up: boolean }> = []
  for (const s of sidecars())
    out.push({ name: s.name, port: s.port, up: await portOpen(s.port) })
  // gsv 模式的 :9880 不归壳拉起，但托盘要能看到它的状态
  if (ttsEngine() === 'gsv')
    out.push({ name: 'Denia 后端', port: 9880, up: await portOpen(9880) })
  return out
}

export function stopAlbionSidecars(): void {
  for (const child of spawned) {
    try {
      child.kill()
    }
    catch {}
  }
  spawned.length = 0
}
