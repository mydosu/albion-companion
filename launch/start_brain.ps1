# 启动沙箱里她的脑（Pi 版）—— 幂等，以端口为准。
# 现在只有 launch/start_all.bat 的第 4 步调它（根入口 一键启动.bat / 一键启动-dev.bat 都先到 start_all）。
# 以前的 Hermes 版启动器 _启动脑WSL.ps1 已于 2026-10-16 删除，要回看见 git 历史（5f755e83 及以前）。
# 跨边界自检：WSL mirrored 模式偶发开机后镜像网卡没挂上，脑在 WSL 里活着但 Windows 摸不到 8650。
# 这里不碰 WSL 本身（WSL 由计划任务 WSLKeepAlive 常年挂着，里面还住着别的项目共用的号池，
# 所以不再 wsl --shutdown）；三次 start.sh 都不通就报 brain-fail，镜像网卡那类毛病交人工。
$ErrorActionPreference = 'Continue'

function Test-PiBrainFromWin {
    try {
        $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8650/health' -UseBasicParsing -TimeoutSec 5
        return (($r.Content -like '*"status"*') -and ($r.Content -like '*"brain": "pi"*'))
    } catch { return $false }
}

for ($i = 1; $i -le 3; $i++) {
    # WSL 里的 Hermes 已于 2026-10-07 删除；她的脑现在只靠 /root/albion-pi 活着。
    wsl -d Ubuntu -u root -- bash -lc "bash /root/albion-pi/start.sh" | Out-Null
    if (Test-PiBrainFromWin) { Write-Output "brain-up (pi)"; exit 0 }
    if ($i -lt 3) { Start-Sleep -Seconds 4 }
}
Write-Output "brain-fail"
Write-Output "提示：脑在 WSL 里活着但 Windows 连不上 8650，多半是镜像网卡没挂上，需要人工执行 wsl --shutdown 后重开 WSL；这会同时断开 WSL 里的号池等其他服务。"
exit 1
