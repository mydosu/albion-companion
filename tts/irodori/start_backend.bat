@echo off
chcp 65001 >nul
rem Local overrides (repo-root config/local.env) - real environment variables win.
call "%~dp0..\..\launch\load_env.bat"
rem 2026-10-30: keep the ja text of each rendered block in the log (see render_queue.speech_log)
if not defined TTS_LOG_TEXT set "TTS_LOG_TEXT=1"
cd /d "%~dp0"
echo ============================================
echo  Irodori-TTS backend (5 ships, single process)  :9889
echo  voices: albion / taihou / shinano / brest / jinshi
echo  engine: Irodori v5 (default ..\irodori-v5\.venv; ALBION_IRODORI_V5 overrides)
echo  emotion/style is decided by the backend, no need for the caller
echo  first load takes ~15s (then resident, 2-7s per sentence)
echo  once you see this line the bridge may start; closing this window stops it
echo ============================================
echo.
rem Controlled voice caption: on by default, 2026-10-26.
if not defined ALBION_VOICE_CAPTION set "ALBION_VOICE_CAPTION=1"
rem 2026-12-18: v4.1 retired; always launch Irodori v5 with its own venv.
if /i "%ALBION_TTS_ENGINE%"=="v4" echo [notice] ALBION_TTS_ENGINE=v4 retired, starting v5 instead.
set "IRODORI_V5_ROOT=%ALBION_IRODORI_V5%"
if not defined IRODORI_V5_ROOT set "IRODORI_V5_ROOT=%~dp0..\irodori-v5"
set "IRODORI_PY=%IRODORI_V5_ROOT%\.venv\Scripts\python.exe"
"%IRODORI_PY%" "%~dp0irodori_serve.py"
if not defined ALBION_SILENT pause
