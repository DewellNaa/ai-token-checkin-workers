<#
  DoubaoWork 每日自动签到 / 凭证同步 —— Windows 计划任务注册脚本

  支持两种模式：
    1) 本地签到模式（不占 Cloudflare Cron）：
       powershell -ExecutionPolicy Bypass -File install-doubao-token-task.ps1 -LocalCheckin
    2) Worker 同步模式：
       powershell -ExecutionPolicy Bypass -File install-doubao-token-task.ps1 -WorkerUrl "https://doubao-daily-credits.xxx.workers.dev" -AdminKey "YOUR_KEY"
#>

param(
  [string]$TaskName = "WorkBuddy-Doubao-Checkin-0915",
  [switch]$LocalCheckin,
  [string]$WorkerUrl = "",
  [string]$AdminKey = "",
  [string]$PythonExe = "D:\agent-reach-venv\Scripts\pythonw.exe"
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ExtractScript = Join-Path $ScriptDir "extract_doubao_token.py"

if (-not (Test-Path $ExtractScript)) {
  Write-Host "[X] 找不到脚本: $ExtractScript" -ForegroundColor Red
  exit 1
}

if (-not (Test-Path $PythonExe)) {
  $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
  if ($cmd) {
    $PythonExe = $cmd.Source
  } else {
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd) { $PythonExe = $cmd.Source }
  }
}

if (-not $PythonExe -or -not (Test-Path $PythonExe)) {
  Write-Host "[X] 未找到 Python 可执行文件" -ForegroundColor Red
  exit 1
}

if ($LocalCheckin) {
  $argStr = "`"$ExtractScript`" --local-checkin"
} else {
  if (-not $WorkerUrl -or -not $AdminKey) {
    Write-Host "[X] 非 -LocalCheckin 模式必须提供 -WorkerUrl 和 -AdminKey" -ForegroundColor Red
    exit 1
  }
  $argStr = "`"$ExtractScript`" --push --worker `"$WorkerUrl`" --key `"$AdminKey`""
}

$action = New-ScheduledTaskAction -Execute $PythonExe -Argument $argStr -WorkingDirectory $ScriptDir
$trigger = New-ScheduledTaskTrigger -Daily -At "09:15"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "[OK] 已注册计划任务: $TaskName (每日 09:15)" -ForegroundColor Green
Write-Host "     执行: $PythonExe $argStr"
