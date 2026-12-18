"""L3 Windows 隔离接线测试：只跑夹具，替换端口检查/服务启动/自检，不停启生产。

覆盖 launch/ 收口后的四个根入口 + 服务 bat 的接线：
  一键启动.bat（构建版，隐藏）、一键启动-dev.bat（dev，可带 show）、launch/start_all.bat（唯一实现）
跑法（Windows）：
  python -m unittest discover -s tests/launch -p 'test_launchers.py' -v
  python -m pytest tests/launch/test_launchers.py -q
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# 根入口 + 会被 start_all 调到的服务 bat（都要保持原编码与 CRLF）
ENTRY_BATS = [
    "一键启动.bat",
    "一键启动-dev.bat",
    "一键关闭.bat",
    "一键安装.bat",
    "launch/start_all.bat",
    "launch/load_env.bat",
    "tts/irodori/start_backend.bat",
    "tts/irodori/start_bridge.bat",
    "tts/stream/start_stream.bat",
    "tts/gsv/start_denia.bat",
    "ear/start_ear.bat",
]

SERVICE_BATS = [
    "tts/irodori/start_backend.bat",
    "tts/irodori/start_bridge.bat",
    "tts/stream/start_stream.bat",
    "ear/start_ear.bat",
    "eyes/start_eyes.bat",
]

EYES_TOKEN = "/".join(["eyes", "token.txt"])
EYES_DIR = "eyes"


@unittest.skipUnless(os.name == "nt", "Windows cmd/PowerShell required")
class Launchers(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="albion launcher ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.records = self.root / "records.jsonl"
        # start_all.bat 用 ALBION_PYTHON 覆盖系统 Python（眼睛和自检都只依赖标准库）
        self.env = dict(os.environ, L3_RECORDS=str(self.records), ALBION_PYTHON=sys.executable)
        self.env.pop("ALBION_SHOW_CONSOLES", None)
        for name in ENTRY_BATS + ["launch/hidden.vbs"]:
            dst = self.root / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, dst)
        # 唯一实现里只保留分支：端口一律空闲、外部动作打桩（不探真端口、不起真服务）
        p = self.root / "launch/start_all.bat"
        text = p.read_bytes().decode("gbk")
        text = text[:text.index(":check\r\n")].rstrip() + (
            "\r\n:check\r\n"
            # 记下 start_all 到底探了哪些端口（gsv/irodori 二选一的用例靠它断言）
            '>>"' + str(self.root / "checks.txt") + '" echo %1\r\n'
            "set PORTFREE=1\r\nexit /b\r\n")
        text = text.replace("ping -n 11 127.0.0.1 >nul", "rem skipped fixture wait")
        text = text.replace('"%SYS_PY%" "%WIFE%\\launch\\check_all.py" 90',
                            "echo FIXTURE_SELF_CHECK")
        text = text.replace('start "" "%WIFE%\\shell\\apps\\stage-tamagotchi\\dist\\win-unpacked\\airi.exe" '
                            '--remote-debugging-port=9335', "echo FIXTURE_EXE")
        p.write_bytes(text.encode("gbk"))
        # 外部依赖全部打桩
        (self.root / "launch/silent_run.ps1").write_text(
            'param([Parameter(Mandatory=$false)][string]$Cmd,[string]$Bat,[string]$BatArgs,'
            '[string]$Log,[switch]$Visible)\n'
            '@{Cmd=$Cmd;Bat=$Bat;BatArgs=$BatArgs;Log=$Log;Visible=[bool]$Visible}'
            ' | ConvertTo-Json -Compress | Add-Content -LiteralPath $env:L3_RECORDS\n',
            encoding="utf-8")
        (self.root / "launch/start_brain.ps1").write_text("exit 0\n", encoding="utf-8")
        widget = self.root / "widget/AlbionStatus.vbs"
        widget.parent.mkdir(parents=True, exist_ok=True)
        widget.write_text("WScript.Quit 0\n", encoding="ascii")
        token = self.root / EYES_TOKEN
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text("fixture-only", encoding="ascii")

    # ---- helpers ---------------------------------------------------------
    def run_entry(self, name, *args):
        result = subprocess.run([os.environ["ComSpec"], "/d", "/c", "call", str(self.root / name), *args],
                                cwd=self.root.parent, env=self.env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("gbk", "replace"))
        rows = [json.loads(s) for s in self.records.read_text(encoding="utf-8-sig").splitlines()]
        return result.stdout.decode("gbk", "replace"), rows

    def assert_services(self, rows, visible):
        bats = [Path(r["Bat"]).name for r in rows if r["Bat"]]
        self.assertEqual(bats, ["start_backend.bat", "start_bridge.bat", "start_stream.bat", "start_ear.bat"])
        self.assertTrue(all(r["Visible"] == visible for r in rows))
        eye = next(r for r in rows if "capture_agent.py" in (r["Cmd"] or ""))
        self.assertIn('"' + str(self.root / EYES_TOKEN) + '"', eye["Cmd"])
        self.assertNotIn("fixture-only", json.dumps(rows))

    def checks(self):
        """start_all 探过的端口（夹具的 :check 会记一行）。"""
        p = self.root / "checks.txt"
        return p.read_text(encoding="utf-8-sig").split() if p.exists() else []

    # ---- 入口 -------------------------------------------------------------
    def test_dev_hidden_from_other_cwd(self):
        out, rows = self.run_entry("一键启动-dev.bat")
        self.assert_services(rows, False)
        self.assertIn("electron-vite dev", rows[-1]["Cmd"])
        self.assertIn("FIXTURE_SELF_CHECK", out)

    def test_dev_show_turns_consoles_on(self):
        out, rows = self.run_entry("一键启动-dev.bat", "show")
        self.assert_services(rows, True)

    def test_build_entry_forwards_hidden_exe(self):
        out, rows = self.run_entry("一键启动.bat")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Bat"], str(self.root / "launch/start_all.bat"))
        self.assertEqual(rows[0]["BatArgs"], "exe __hidden")
        self.assertEqual(rows[0]["Log"], str(self.root / "logs/start_hidden.log"))

    def test_prod_selects_exe(self):
        exe = self.root / "shell/apps/stage-tamagotchi/dist/win-unpacked/airi.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
        out, rows = self.run_entry("launch/start_all.bat", "exe")
        self.assert_services(rows, False)
        self.assertIn("FIXTURE_EXE", out)
        self.assertFalse(any("electron-vite" in r["Cmd"] for r in rows))

    def test_missing_exe_falls_back_to_dev(self):
        out, rows = self.run_entry("launch/start_all.bat", "exe")
        self.assert_services(rows, False)
        self.assertIn("electron-vite dev", rows[-1]["Cmd"])

    def test_local_env_reaches_start_all(self):
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "local.env").write_text("ALBION_SHOW_CONSOLES=1\n", encoding="utf-8")
        out, rows = self.run_entry("一键启动-dev.bat")           # 没带 show，靠 local.env
        self.assert_services(rows, True)

    # ---- TTS 二选一（ALBION_TTS_ENGINE） ------------------------------------
    def test_default_engine_is_v5(self):
        out, rows = self.run_entry("launch/start_all.bat", "dev")
        bats = [Path(r["Bat"]).name for r in rows if r["Bat"]]
        self.assertEqual(bats, ["start_backend.bat", "start_bridge.bat", "start_stream.bat", "start_ear.bat"])
        self.assertIn("9889", self.checks())                     # 只探 Irodori
        self.assertNotIn("9880", self.checks())
        self.assertIn("启动 TTS 后端 :9889（v5 引擎）", out)

    def test_irodori_and_unknown_fall_back_to_v5(self):
        (self.root / "config").mkdir(exist_ok=True)
        for val in ("irodori", "bad-engine"):
            (self.root / "config" / "local.env").write_text(f"ALBION_TTS_ENGINE={val}\n", encoding="utf-8")
            self.records.unlink(missing_ok=True)
            (self.root / "checks.txt").unlink(missing_ok=True)
            out, rows = self.run_entry("launch/start_all.bat", "dev")
            bats = [Path(r["Bat"]).name for r in rows if r["Bat"]]
            self.assertEqual(bats, ["start_backend.bat", "start_bridge.bat", "start_stream.bat", "start_ear.bat"], val)
            self.assertIn("启动 TTS 后端 :9889（v5 引擎）", out, val)

    def test_retired_v4_falls_back_to_v5(self):
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "local.env").write_text("ALBION_TTS_ENGINE=v4\n", encoding="utf-8")
        out, rows = self.run_entry("launch/start_all.bat", "dev")
        bats = [Path(r["Bat"]).name for r in rows if r["Bat"]]
        self.assertEqual(bats, ["start_backend.bat", "start_bridge.bat", "start_stream.bat", "start_ear.bat"])
        self.assertIn("ALBION_TTS_ENGINE=v4（v4.1 已下线），改按 v5 跑", out)
        self.assertIn("启动 TTS 后端 :9889（v5 引擎）", out)

    def test_gsv_engine_starts_denia_and_skips_irodori(self):
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "local.env").write_text("ALBION_TTS_ENGINE=gsv\n", encoding="utf-8")
        out, rows = self.run_entry("launch/start_all.bat", "dev")
        bats = [Path(r["Bat"]).name for r in rows if r["Bat"]]
        self.assertEqual(bats, ["start_denia.bat", "start_bridge.bat", "start_stream.bat", "start_ear.bat"])
        self.assertIn("9880", self.checks())                     # 探的是 Denia
        self.assertNotIn("9889", self.checks())                  # 不起 Irodori
        self.assertIn("启动 Denia 后端 :9880", out)
        self.assertNotIn("启动 TTS 后端 :9889", out)
        self.assert_services_no_irodori(rows)

    def assert_services_no_irodori(self, rows):
        self.assertFalse(any("irodori_serve" in (r["Bat"] or "") or "start_backend" in (r["Bat"] or "")
                             for r in rows))

    def test_stop_all_covers_both_tts_backends(self):
        text = (ROOT / "launch/stop_all.bat").read_bytes().decode("gbk")
        # 关的时候两个后端都收：一对在 :killport 前，一对在收尾核对前
        self.assertEqual(text.count("(9889 9880 9881 9885 9882 8650 8790 9335)"), 2)

    def test_check_all_follows_engine(self):
        text = (ROOT / "launch/check_all.py").read_text(encoding="utf-8")
        self.assertIn("ALBION_TTS_ENGINE", text)
        self.assertIn("config", text)
        self.assertIn("local.env", text)
        self.assertIn("9880", text)                              # gsv
        self.assertIn("9889", text)                              # irodori

    def test_env_example_documents_engine_switch(self):
        text = (ROOT / "config/local.env.example").read_text(encoding="utf-8")
        self.assertIn("ALBION_TTS_ENGINE=v5", text)
        self.assertIn("ALBION_GSV_DEVICE=cuda", text)
        self.assertNotIn("ALBION_START_DENIA", text)
        start_all = (ROOT / "launch/start_all.bat").read_bytes().decode("gbk")
        self.assertIn("ALBION_TTS_ENGINE", start_all)
        self.assertNotIn("ALBION_START_DENIA", start_all)

    # ---- 静态约束 ---------------------------------------------------------
    def test_batch_encoding_and_crlf(self):
        for name in ENTRY_BATS + ["launch/hidden.vbs"]:
            raw = (ROOT / name).read_bytes()
            raw.decode("gbk")                                    # GBK 超集能读纯 ASCII
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), name)

    def test_service_bats_load_local_env(self):
        for name in SERVICE_BATS:
            text = (ROOT / name).read_bytes().decode("gbk")
            self.assertIn("load_env.bat", text, name)

    def test_only_start_all_starts_things(self):
        start_all = (ROOT / "launch/start_all.bat").read_bytes()
        self.assertIn(b"netstat", start_all)
        for name in ENTRY_BATS + ["eyes/start_eyes.bat"]:
            if name == "launch/start_all.bat":
                continue
            raw = (ROOT / name).read_bytes()
            self.assertNotIn(b"netstat", raw, name)
        for name in ["一键启动.bat", "一键启动-dev.bat", "一键关闭.bat", "一键安装.bat"]:
            self.assertNotIn(b"capture_agent.py", (ROOT / name).read_bytes(), name)

    def test_launchers_never_kill_wsl(self):
        """WSL 里还住着号池等别的项目：launch/ 下的脚本只许提示人工处理，不许自己关 WSL。"""
        kill = re.compile(r"\bwsl(?:\.exe)?\b[^\n]*\s(?:--shutdown|--terminate|-t)\b", re.I)
        offenders = []
        for path in sorted((ROOT / "launch").iterdir()):
            suffix = path.suffix.lower()
            if suffix not in (".ps1", ".bat"):
                continue
            text = path.read_bytes().decode("gbk" if suffix == ".bat" else "utf-8-sig")
            if suffix == ".ps1":
                text = re.sub(r"<#.*?#>", "", text, flags=re.S)      # 块注释
            for line in text.splitlines():
                head = line.strip()
                if head.startswith("#") or head.lower().startswith(("rem ", "rem\t", "::", "@rem")):
                    continue
                # 去掉引号里的字面量：Write-Output 的提示文案含这几个字，但不算执行命令
                code = re.sub(r"'[^']*'|\"[^\"]*\"", "", line)
                if kill.search(code):
                    offenders.append(path.name + ": " + head)
        self.assertEqual([], offenders)

    def test_old_forwarders_are_gone(self):
        for name in ["_silent_run.ps1", "_启动脑Pi.ps1", "_收控制台.ps1", "_静默启动.vbs",
                     "一键启动-构建版.bat", "一键启动-构建版-隐藏.vbs",
                     "pet",
                     "tools/albion_brain_watch.ps1",
                     "tts/irodori/启动Irodori后端.bat", "tts/irodori/启动TTS桥.bat"]:
            self.assertFalse((ROOT / name).exists(), name)

    # ---- 真跑一遍小东西 ---------------------------------------------------
    def test_real_silent_helper_handles_spaces_and_cmd_form(self):
        helper = ROOT / "launch/silent_run.ps1"
        target = self.root / "tiny batch.bat"
        marker = self.root / "marker.txt"
        target.write_bytes(('@echo off\r\necho %1>"' + str(marker) + '"\r\n').encode("gbk"))
        subprocess.run(["powershell", "-NoProfile", "-File", str(helper), "-Bat", str(target),
                        "-BatArgs", "success", "-Log", str(self.root / "new logs/run.log")],
                       check=True, capture_output=True, timeout=10)
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(.02)
        self.assertEqual(marker.read_text().strip(), "success")
        marker.unlink()
        command = 'call "' + str(target) + '" alias'
        subprocess.run(["powershell", "-NoProfile", "-File", str(helper), "-Cmd", command],
                       check=True, capture_output=True, timeout=10)
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(.02)
        self.assertEqual(marker.read_text().strip(), "alias")

    def test_eye_command_executes_with_spaces_and_preserves_arguments(self):
        out, rows = self.run_entry("一键启动-dev.bat")
        command = next(r["Cmd"] for r in rows if "capture_agent.py" in r["Cmd"])
        script = self.root / EYES_DIR / "capture_agent.py"
        marker = self.root / "arguments.json"
        script.write_text("import sys,json\nfrom pathlib import Path\nPath(" + repr(str(marker)) +
                          ").write_text(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        subprocess.run(["powershell", "-NoProfile", "-File", str(ROOT / "launch/silent_run.ps1"),
                        "-Cmd", command], check=True, capture_output=True, timeout=10)
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(.02)
        self.assertEqual(json.loads(marker.read_text()),
                         ["--port", "8790", "--token-file", str(self.root / EYES_TOKEN),
                          "--max-width", "0", "--bind", "127.0.0.1"])

    def test_hidden_vbs_runs_dragged_batch(self):
        vbs = ROOT / "launch/hidden.vbs"
        batch = self.root / "dragged batch.bat"
        marker = self.root / "dragged.txt"
        batch.write_bytes(('@echo off\r\necho ran>"' + str(marker) + '"\r\n').encode("gbk"))
        subprocess.run(["cscript", "//nologo", str(vbs), str(batch)], env=self.env,
                       check=True, capture_output=True, timeout=15)
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(.02)
        self.assertTrue(marker.exists(), "hidden.vbs 没有把拖进来的 bat 跑起来")


if __name__ == "__main__":
    unittest.main()

