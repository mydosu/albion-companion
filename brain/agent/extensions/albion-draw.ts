/**
 * albion-draw —— 她自己画画（2026-10-14）。
 *
 * Hermes 时期她能生成图片；号池（grokpool）里有 grok-imagine-image 系列。
 * 画好的图存进她的画廊 /root/家/画廊/画的/，并把图本身交回给她自己看（看过才说画了什么）。
 * 一张约 30 秒；画不出来照实说。
 *
 * 2026-10-27 加「参照图」：本地图先传公开图床 catbox 换 https 直链（/images/edits 也收
 * data:image/...;base64 的入参，见 provider/web/attachments.go 的 loadChatImage）。
 * 同夜实测：两种入参都不报错、也都能出图，但出的图和输入图毫无关系——上游 issue #1012
 * 说这是账号被风控/降智，编辑请求会丢掉输入图、返回固定的那几张风景图。所以这条路
 * 眼下不通，问题不在参数也不在图床。
 * 注意：上传=那张图在公网上谁都看得到，私密的图别走这条路。
 *
 * 2026-12-08 画图后端换成 agy 的内置生图（ALBION_DRAW_BACKEND，默认 agy）：
 * 号池那条路当天实测已经不可用——62 个 grok_web 号的 image_pro 配额全是 0/0（2.0 / 主模型 /
 * edit 全 429），lite 虽然 200 但出的图不跟提示词（两句不相干提示词落回同一张旧图），
 * 还会发错图。agy 1.5.18 自带 `image-generator` 子代理（工具 `generate_image`，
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
// 2.0 实测：同一句提示，构图和光影明显比 grok-imagine-image 好（灯的结构对、不糊），慢约 7 秒（26s vs 19s）
const MODEL = process.env.ALBION_DRAW_MODEL || "grok-imagine-image-2.0";
const EDIT_MODEL = process.env.ALBION_DRAW_EDIT_MODEL || "grok-imagine-image-edit";

/** 画图后端：agy（默认，agy 内置生图）| grokpool（原来的号池，留作回滚开关） */
const BACKEND = () => (process.env.ALBION_DRAW_BACKEND || "agy").trim().toLowerCase();
const AGY_BIN = () => process.env.ALBION_DRAW_AGY_BIN || process.env.ALBION_AGY_BIN || "/root/.local/bin/agy";
/** agy 的 app data（真实的那份，只从里面拷两个文件） */
const AGY_APP_DATA = () => process.env.ALBION_DRAW_AGY_APP_DATA || "/root/.gemini/antigravity-cli";
/**
 * 一次生图的墙钟上限。宿主一轮的总预算是 ALBION_RUN_TIMEOUT（server.py:93 / agy_client.py:42，默认 420 秒），
 * 这里必须留在它里面：150 秒 ≈ 实测 40~110 秒再留一截余量，超时就 kill 掉子进程。
 */
const DRAW_TIMEOUT_MS = () => Number(process.env.ALBION_DRAW_TIMEOUT || "") > 0 ? Number(process.env.ALBION_DRAW_TIMEOUT) * 1000 : 150_000;

const text = (t: string) => ({ content: [{ type: "text" as const, text: t }] });

function pool(): { base: string; key: string } {
	const dir = process.env.PI_CODING_AGENT_DIR || "/root/albion-pi/agent";
	const cfg = JSON.parse(readFileSync(join(dir, "models.json"), "utf-8"));
	const p = cfg?.providers?.grokpool || {};
	return { base: String(p.baseUrl || "http://127.0.0.1:8000/v1").replace(/\/+$/, ""), key: String(p.apiKey || "") };
}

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

/**
 * 把本地图传到公开图床，换一个 https 直链（catbox 永久公开，tmpfiles 只有 24 小时）。
 * 走 curl 子进程而不是 node 的 fetch：这台机器上 node fetch 不走代理、连 catbox 直接超时（2026-10-27 实测），curl 能通。
 * 只有 grokpool 后端用得上。
 */
async function toPublicUrl(path: string, mime: string): Promise<string> {
	const typeArg = `;type=${mime}`;
	try {
		const { stdout } = await run("curl", ["-s", "--max-time", "120", "-F", "reqtype=fileupload", "-F", `fileToUpload=@${path}${typeArg}`, "https://catbox.moe/user/api.php"], { maxBuffer: 4 * 1024 * 1024 });
		const t = stdout.trim();
		if (/^https:\/\//.test(t)) return t;
	} catch {
		/* 换下一个图床 */
	}
	try {
		const { stdout } = await run("curl", ["-s", "--max-time", "120", "-F", `file=@${path}${typeArg}`, "https://tmpfiles.org/api/v1/upload"], { maxBuffer: 4 * 1024 * 1024 });
		const j = JSON.parse(stdout) as { data?: { url?: string } };
		const m = String(j?.data?.url || "").match(/^https?:\/\/tmpfiles\.org\/(.+)$/);
		if (m) return `https://tmpfiles.org/dl/${m[1]}`;
	} catch {
		/* 也是没成 */
	}
	throw new Error("两个图床都没换成 https 直链（catbox / tmpfiles）");
}

export type DrawArgs = { prompt: string; reference?: string };

export type DrawResult = { path: string; bytes: Buffer; mimeType: string; usedReference: boolean };

/** 存进画廊，返回和以前一样的结构 */
function saveToGallery(bytes: Buffer, mimeType: string, usedReference: boolean): DrawResult {
	const ext = mimeType.includes("png") ? "png" : mimeType === "image/webp" ? "webp" : mimeType === "image/gif" ? "gif" : "jpg";
	if (!existsSync(OUT_DIR())) mkdirSync(OUT_DIR(), { recursive: true });
	const stamp = new Date().toLocaleString("sv-SE", { timeZone: "Asia/Shanghai" }).replace(/[: ]/g, "").replace(/-/g, "");
	const path = join(OUT_DIR(), `${stamp}.${ext}`);
	writeFileSync(path, bytes);
	return { path, bytes, mimeType, usedReference };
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
		return saveToGallery(bytes, mimeType, false);
	} finally {
		try {
			rmSync(tmpRoot, { recursive: true, force: true });
		} catch {
			/* 删不掉也不能影响画图结果 */
		}
	}
}

/** grokpool 后端（原来的路，留作回滚开关 ALBION_DRAW_BACKEND=grokpool） */
async function drawViaGrokpool(prompt: string, reference?: string): Promise<DrawResult> {
	const { base, key } = pool();
	const auth = { authorization: "Bearer " + key };

	let url = `${base}/images/generations`;
	let body: Record<string, unknown> = { model: MODEL, prompt, n: 1 };
	let usedReference = false;

	if (reference) {
		let refUrl: string;
		if (/^https:\/\//.test(reference)) refUrl = reference;
		else {
			const p = reference.replace(/^~/, "/root");
			if (!existsSync(p)) throw new Error(`找不到参照图：${p}`);
			refUrl = await toPublicUrl(p, sniffMime(readFileSync(p)));
		}
		url = `${base}/images/edits`;
		body = { model: EDIT_MODEL, prompt, n: 1, image: { url: refUrl } };
		usedReference = true;
	}

	const r = await fetch(url, { method: "POST", headers: { "content-type": "application/json", ...auth }, body: JSON.stringify(body), signal: AbortSignal.timeout(180_000) });
	if (!r.ok) throw new Error(`号池返回 ${r.status}：${(await r.text()).slice(0, 200)}`);
	const item = ((await r.json())?.data?.[0] ?? {}) as { b64_json?: string; url?: string; mime_type?: string };
	let bytes: Buffer;
	if (item.b64_json) bytes = Buffer.from(String(item.b64_json), "base64");
	else if (item.url) {
		const img = await fetch(String(item.url), { headers: auth, signal: AbortSignal.timeout(60_000) });
		if (!img.ok) throw new Error(`图画好了但取不回来（${img.status}）`);
		bytes = Buffer.from(await img.arrayBuffer());
	} else throw new Error("号池这次没给图");

	const mimeType = String(item.mime_type || "image/jpeg");
	return saveToGallery(bytes, mimeType, usedReference);
}

/** 画一张图，返回存档路径（给工具用，也方便单独跑一次自测） */
export async function drawImage({ prompt, reference }: DrawArgs): Promise<DrawResult> {
	if (BACKEND() === "grokpool") return drawViaGrokpool(prompt, reference);
	if (reference) {
		// agy 的 generate_image 支不支持本地参照图没验过（它只肯把结果写进 artifact 目录），先别硬做。
		throw new Error("agy 后端暂不支持参照图（要照着图改，先用 ALBION_DRAW_BACKEND=grokpool）");
	}
	return drawViaAgy(prompt);
}

export default function albionDraw(pi: ExtensionAPI) {
	pi.registerTool({
		name: "draw",
		label: "画画",
		description:
			"自己画一张图：prompt 写想画什么（中文或英文都行，写清主体、场景、风格）。约 1~2 分钟；画好存进 /root/家/画廊/画的/，并把图交给我看。" +
			"想照着某张图改（图生图），把那张图的本地路径写进 reference——注意它会被传到公开图床上换 https 直链，所以私密的图先别用这条路。" +
			"看过图再说画了什么；画不出来就照实说。",
		promptSnippet: "draw：自己画一张图（存进画廊）；给 reference 就照着那张图改",
		parameters: Type.Object({
			prompt: Type.String({ description: "想画什么" }),
			reference: Type.Optional(Type.String({ description: "参照图的本地路径（可选）；给了就照着它改画" })),
		}),
		async execute(_toolCallId, params) {
			const prompt = String(params.prompt ?? "").trim().slice(0, 1000);
			if (!prompt) return text("要写想画什么（prompt）。");
			const reference = params.reference ? String(params.reference) : undefined;
			try {
				const { path, bytes, mimeType, usedReference } = await drawImage({ prompt, reference });
				const kb = Math.round(bytes.length / 1024);
				const head = usedReference ? `【画好了（照着参照图改的）】` : `【画好了】`;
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
