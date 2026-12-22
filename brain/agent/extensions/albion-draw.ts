/**
 * albion-draw —— 她自己画画（2026-10-14）。
 *
 * 画图走 agy 的内置生图（2026-12-08 起）：
 * agy 1.5.18 自带 `image-generator` 子代理（工具 `generate_image`，
 * 底下是 gemini-3.1-flash-image），实测跟提示词、一张约 40~110 秒。
 *
 * agy 后端的做法：每次画图**起一次隔离的一次性 `agy -p`**，不动她的生产会话：
 *   · 临时 HOME（只从真实 app data 现拷 oauth token + installation_id，别的一概不带）
 *     → agy 看不到她的 conversations / brain / state；
 *   · 临时工作目录；
 *   · env 必须带 AGY_CLI_DISABLE_AUTO_UPDATE=true —— 2026-12-08 那次只读探针没带这个，
 *     agy 当场把自己的 binary 从 1.5.18 自动升到了 1.5.26（生产 agy_client.py:221 是带的）；
 *   · `generate_image` 只能把 .jpg 自动写进 <app data>/brain/<conversationId>/，
 *     不允许指定输出路径，所以跑完去那儿按 mtime 取最新一张，再拷进画廊；
 *   · 不管成功失败，临时 HOME / 工作目录都删掉。
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, openSync, closeSync, readFileSync, readSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { execFile } from "node:child_process";
import { promisify } from "node:util";

const run = promisify(execFile);

const OUT_DIR = () => process.env.ALBION_DRAW_DIR || "/root/家/画廊/画的";
const AGY_BIN = () => process.env.ALBION_DRAW_AGY_BIN || process.env.ALBION_AGY_BIN || "/root/.local/bin/agy";
/** agy 的 app data（真实的那份，只从里面拷两个文件） */
const AGY_APP_DATA = () => process.env.ALBION_DRAW_AGY_APP_DATA || "/root/.gemini/antigravity-cli";
/**
 * 一次生图的墙钟上限。宿主一轮的总预算是 ALBION_RUN_TIMEOUT（server.py:93 / agy_client.py:42，默认 420 秒），
 * 这里必须留在它里面：150 秒 ≈ 实测 40~110 秒再留一截余量，超时就 kill 掉子进程。
 */
const DRAW_TIMEOUT_MS = () => Number(process.env.ALBION_DRAW_TIMEOUT || "") > 0 ? Number(process.env.ALBION_DRAW_TIMEOUT) * 1000 : 150_000;

const text = (t: string) => ({ content: [{ type: "text" as const, text: t }] });

/** 按文件头认图片类型（文件名靠不住：实测有 .png 其实是 jpeg） */
function sniffMime(buf: Buffer): string {
	const h = buf.slice(0, 4).toString("hex");
	if (h.startsWith("ffd8")) return "image/jpeg";
	if (h.startsWith("8950")) return "image/png";
	if (h.startsWith("4749")) return "image/gif";
	if (h.startsWith("5249")) return "image/webp";
	return "image/jpeg";
}

/** 按文件头判断是不是一张能用的图片（只读前 4 字节，别把整张图读进内存） */
function looksLikeImage(path: string): boolean {
	let fd: number | undefined;
	try {
		fd = openSync(path, "r");
		const head = Buffer.alloc(4);
		const n = readSync(fd, head, 0, 4, 0);
		if (n < 4) return false;
		const h = head.toString("hex");
		return h.startsWith("ffd8") || h.startsWith("8950") || h.startsWith("4749") || h.startsWith("5249");
	} catch {
		return false;
	} finally {
		if (fd !== undefined) {
			try {
				closeSync(fd);
			} catch {
				/* 关不掉也不影响判断 */
			}
		}
	}
}

export type DrawArgs = { prompt: string };

export type DrawResult = { path: string; bytes: Buffer; mimeType: string };

/** 存进画廊，返回和以前一样的结构 */
function saveToGallery(bytes: Buffer, mimeType: string): DrawResult {
	const ext = mimeType.includes("png") ? "png" : mimeType === "image/webp" ? "webp" : mimeType === "image/gif" ? "gif" : "jpg";
	if (!existsSync(OUT_DIR())) mkdirSync(OUT_DIR(), { recursive: true });
	const stamp = new Date().toLocaleString("sv-SE", { timeZone: "Asia/Shanghai" }).replace(/[: ]/g, "").replace(/-/g, "");
	const path = join(OUT_DIR(), `${stamp}.${ext}`);
	writeFileSync(path, bytes);
	return { path, bytes, mimeType };
}

/** 从 agy 的 app data 里找出这次新产出的图片（只认 <app data>/brain/<conversationId>/ 下的顶层文件） */
function newestGeneratedImage(appData: string, sinceMs: number): string | null {
	const brain = join(appData, "brain");
	let convDirs: string[];
	try {
		convDirs = readdirSync(brain, { withFileTypes: true }).filter((d) => d.isDirectory()).map((d) => join(brain, d.name));
	} catch {
		return null;
	}
	const candidates: { path: string; mtime: number }[] = [];
	for (const dir of convDirs) {
		let entries;
		try {
			entries = readdirSync(dir, { withFileTypes: true });
		} catch {
			continue;
		}
		for (const e of entries) {
			if (!e.isFile() || e.name.startsWith(".")) continue; // 跳过 .system_generated/、.user_uploaded/ 里的副本
			if (!/\.(jpe?g|png|webp|gif)$/i.test(e.name)) continue;
			const path = join(dir, e.name);
			let st;
			try {
				st = statSync(path);
			} catch {
				continue;
			}
			// 只认这次跑出来的（留 2 秒余量给时钟抖动）
			if (st.mtimeMs < sinceMs - 2000) continue;
			candidates.push({ path, mtime: st.mtimeMs });
		}
	}
	if (!candidates.length) return null;
	candidates.sort((a, b) => b.mtime - a.mtime);
	const best = candidates[0].path;
	return looksLikeImage(best) ? best : null;
}

/** 把 agy 报的已知错误翻成人话；认不出来就返回 null（交给「没给出图片」那条兜底） */
function specificAgyFailure(output: string): string | null {
	const s = output.toLowerCase();
	if (s.includes("image generation quota")) return "agy 的生图额度用完了（image generation quota exceeded），过一会儿再试";
	if (s.includes("no image generation models available")) return "agy 说当前没有可用的生图模型（no image generation models available）";
	if (s.includes("no capacity available")) return "agy 的生图上游暂时没容量（no capacity available），过一会儿再试";
	if (s.includes("exhausted your quota") || s.includes("resource_exhausted")) return "agy 的额度用完了";
	if (s.includes("unauthenticated")) return "agy 没登录或登录过期了（unauthenticated）";
	return null;
}

/**
 * agy 后端：起一次隔离的一次性 `agy -p` 让它生成图片，再从临时 HOME 里把图取回来。
 * 全程不碰她的生产 app data：token 是拷进临时 HOME 的，跑完整个临时目录删掉。
 */
async function drawViaAgy(prompt: string): Promise<DrawResult> {
	const startedAt = Date.now();
	const tmpRoot = mkdtempSync(join(tmpdir(), "albion-draw-"));
	const tempHome = join(tmpRoot, "home");
	const tempAppData = join(tempHome, ".gemini", "antigravity-cli");
	const workDir = join(tmpRoot, "work");
	try {
		mkdirSync(tempAppData, { recursive: true });
		mkdirSync(workDir, { recursive: true });

		const real = AGY_APP_DATA();
		for (const name of ["antigravity-oauth-token", "installation_id"]) {
			const src = join(real, name);
			if (!existsSync(src)) throw new Error(`agy 的 ${name} 不在 ${real}，先用 agy 登录一次`);
			copyFileSync(src, join(tempAppData, name));
		}

		const instruction =
			`生成一张图：${prompt}\n` +
			"（直接用你的生图能力生成，不要写代码/命令行去画，也不要额外做精修或格式转换。）";
		const timeoutMs = DRAW_TIMEOUT_MS();
		let stdout = "";
		let killed = false;
		try {
			const res = await run(AGY_BIN(), ["-p", instruction, "--dangerously-skip-permissions", `--print-timeout=${Math.max(30, Math.round(timeoutMs / 1000) - 10)}s`], {
				cwd: workDir,
				timeout: timeoutMs,
				killSignal: "SIGKILL",
				maxBuffer: 8 * 1024 * 1024,
				env: {
					...process.env,
					HOME: tempHome,
					PATH: `${dirname(AGY_BIN())}:${process.env.PATH || "/usr/local/bin:/usr/bin:/bin"}`,
					// 必须带上：不带的话 agy 会自己更新自己的 binary（2026-12-08 踩过，1.5.18 → 1.5.26）
					AGY_CLI_DISABLE_AUTO_UPDATE: "true",
				},
			});
			stdout = `${res.stdout || ""}\n${res.stderr || ""}`;
		} catch (e) {
			const err = e as { killed?: boolean; signal?: string; stdout?: string; stderr?: string; message?: string };
			killed = Boolean(err.killed) || err.signal === "SIGKILL";
			stdout = `${err.stdout || ""}\n${err.stderr || ""}\n${err.message || ""}`;
			if (killed) throw new Error(`agy 生图超时（${Math.round(timeoutMs / 1000)} 秒）被掐掉，这次没画出来`);
			const reason = specificAgyFailure(stdout);
			if (reason) throw new Error(reason);
			// 认不出的失败：别急着报错，先看临时 HOME 里到底有没有落图（agy 可能没写完 stdout 就退出）
		}

		const found = newestGeneratedImage(tempAppData, startedAt);
		if (!found) throw new Error(`agy 没给出图片${stdout.trim() ? `（${stdout.trim().slice(-160).replace(/\s+/g, " ")}）` : ""}`);

		const bytes = readFileSync(found);
		const mimeType = sniffMime(bytes);
		return saveToGallery(bytes, mimeType);
	} finally {
		try {
			rmSync(tmpRoot, { recursive: true, force: true });
		} catch {
			/* 删不掉也不能影响画图结果 */
		}
	}
}

/** 画一张图，返回存档路径（给工具用，也方便单独跑一次自测） */
export async function drawImage({ prompt }: DrawArgs): Promise<DrawResult> {
	return drawViaAgy(prompt);
}

export default function albionDraw(pi: ExtensionAPI) {
	pi.registerTool({
		name: "draw",
		label: "画画",
		description:
			"自己画一张图：prompt 写想画什么（中文或英文都行，写清主体、场景、风格）。约 1~2 分钟；画好存进 /root/家/画廊/画的/，并把图交给我看。" +
			"看过图再说画了什么；画不出来就照实说。",
		promptSnippet: "draw：自己画一张图（存进画廊）",
		parameters: Type.Object({
			prompt: Type.String({ description: "想画什么" }),
		}),
		async execute(_toolCallId, params) {
			const prompt = String(params.prompt ?? "").trim().slice(0, 1000);
			if (!prompt) return text("要写想画什么（prompt）。");
			try {
				const { path, bytes, mimeType } = await drawImage({ prompt });
				const kb = Math.round(bytes.length / 1024);
				const head = `【画好了】`;
				return {
					content: [
						{ type: "text" as const, text: `${head}存在 ${path}（${kb}KB）。下面就是这张图，看过再说画了什么。` },
						{ type: "image" as const, data: bytes.toString("base64"), mimeType },
					],
				};
			} catch (e) {
				return text(`画画失败：${String((e as Error)?.message || e).slice(0, 200)}`);
			}
		},
	});
}
