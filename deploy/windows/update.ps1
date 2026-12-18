# Trend terminal - automatic updater (Windows). ASCII only: Windows PowerShell 5.1 reads BOM-less files as ANSI.
#
# Registered by install.ps1 as the scheduled task "TrendTerminal-Update" (runs as SYSTEM, daily 16:20 and 20:20 KST).
#   1) Ask GitHub which commit is on the "stable" branch. That branch only moves after the Windows test run
#      (.github/workflows/windows.yml) passed on that exact commit, so untested code never reaches the PC.
#   2) Same as installed (app\VERSION) -> nothing to do.
#   3) Only between 16:00 and 22:00 KST (Korean market closed, US market not open yet).
#   4) Download -> install packages -> compile + import check. Any failure here: the running robot is not touched.
#   5) Keep a copy of the current program (app.prev), stop, copy the new program, start.
#      If the terminal does not answer within 3 minutes -> put app.prev back and start again (rollback).
#   6) Leave a note so the robot tells you on Telegram which version it now runs.
# Settings and records (C:\TrendTerminal\autotrade) are never touched.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}
$env:PYTHONUTF8 = '1'; $env:PYTHONIOENCODING = 'utf-8'

$REPO = 'namnyange-prog/trend-terminal'
$BASE = if ($env:TT_BASE) { $env:TT_BASE } else { 'C:\TrendTerminal' }
$APP  = Join-Path $BASE 'app'
$PREV = Join-Path $BASE 'app.prev'
$AH   = Join-Path $BASE 'autotrade'
$PY   = Join-Path $BASE 'python\python.exe'
$TASK = 'TrendTerminal'
$PORT = 8787
$LOG  = Join-Path $AH 'data\logs\update.log'

function Log($m) {
  $line = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss') + ' ' + $m
  try { New-Item -ItemType Directory -Force -Path (Split-Path $LOG) | Out-Null; Add-Content -Path $LOG -Value $line -Encoding UTF8 } catch {}
  Write-Host $line
}
function Note($kind, $ver, $msg) {
  $o = @{ kind = $kind; version = $ver; msg = $msg; t = (Get-Date).ToString('s') } | ConvertTo-Json -Compress
  try { Set-Content -Path (Join-Path $AH 'data\update_note.json') -Value $o -Encoding ASCII } catch {}
}
function Native($exe, [string[]]$argv) {     # run a program; stderr text must not abort (Windows PowerShell 5.1)
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { & $exe @argv 2>&1 | ForEach-Object { "$_" } | Select-Object -Last 5 | ForEach-Object { Log ('  ' + $_) } } finally { $ErrorActionPreference = $old }
  $rc = $LASTEXITCODE; $global:LASTEXITCODE = 0; return $rc
}
function StopRobot {
  if (Get-ScheduledTask -TaskName $TASK -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName $TASK -ErrorAction SilentlyContinue }
  $pat = '*' + $BASE + '*'
  Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like $pat } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 3
}
function Up($secs) {
  for ($i = 0; $i -lt ($secs / 3); $i++) {
    Start-Sleep -Seconds 3
    try { Invoke-WebRequest -Uri "http://127.0.0.1:$PORT/api/me" -UseBasicParsing -TimeoutSec 3 | Out-Null; return $true } catch {}
  }
  return $false
}
function Mirror($from, $to) {
  & robocopy.exe $from $to /MIR /XD .git trend_data __pycache__ .venv node_modules /NFL /NDL /NJH /NJS /NP | Out-Null
  $rc = $LASTEXITCODE; $global:LASTEXITCODE = 0
  if ($rc -ge 8) { throw "copy failed (robocopy $rc)" }
}

$stage = 'start'; $want = ''
try {
  # time window (KST): 16:00-22:00 only, unless forced (tests)
  $kst = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, 'Korea Standard Time')
  $hm = $kst.Hour * 60 + $kst.Minute
  if (-not $env:TT_FORCE -and ($hm -lt 960 -or $hm -ge 1320)) { Log "skip: outside 16:00-22:00 KST ($($kst.ToString('HH:mm')))"; exit 0 }
  if (-not (Test-Path $PY) -or -not (Test-Path (Join-Path $APP 'tools\autotrade.py'))) { Log 'skip: not installed'; exit 0 }

  # which version
  $cur = ''
  $vf = Join-Path $APP 'VERSION'
  if (Test-Path $vf) { $cur = (Get-Content $vf -Raw).Trim() }
  if ($env:TT_UPDATE_SRC) { $want = if ($env:TT_UPDATE_VER) { $env:TT_UPDATE_VER } else { 'local' } }
  else {
    $want = (Invoke-RestMethod -Uri "https://api.github.com/repos/$REPO/commits/stable" -Headers @{ 'User-Agent' = 'trend-terminal-updater' } -TimeoutSec 30).sha
  }
  if (-not $want) { throw 'could not read the stable version' }
  if ($want -eq $cur) { Log "up to date ($($cur.Substring(0, [Math]::Min(7, $cur.Length))))"; exit 0 }
  Log "update $cur -> $want"

  # download + check (robot keeps running)
  $stage = 'check'
  $tmp = Join-Path $env:TEMP ('tt-up-' + [guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Force -Path $tmp | Out-Null
  if ($env:TT_UPDATE_SRC) { $src = $env:TT_UPDATE_SRC }
  else {
    Invoke-WebRequest -Uri "https://codeload.github.com/$REPO/zip/$want" -OutFile (Join-Path $tmp 'src.zip') -UseBasicParsing -TimeoutSec 300
    Expand-Archive -Path (Join-Path $tmp 'src.zip') -DestinationPath $tmp -Force
    $src = (Get-ChildItem $tmp -Directory | Select-Object -First 1).FullName
  }
  if (-not (Test-Path (Join-Path $src 'tools\autotrade.py'))) { throw 'downloaded program is incomplete' }
  $rc = Native $PY @('-m', 'pip', 'install', '-q', '--disable-pip-version-check', '--no-warn-script-location', '-r', (Join-Path $src 'requirements.txt'))
  if ($rc -ne 0) { throw "package install failed ($rc)" }
  $rc = Native $PY @('-X', 'utf8', '-c', "import compileall,sys; sys.exit(0 if compileall.compile_dir(r'$src\tools', quiet=1) else 1)")
  if ($rc -ne 0) { throw 'new program has a syntax error' }
  $rc = Native $PY @('-X', 'utf8', '-c', "import sys; sys.path.insert(0, r'$src\tools'); import kis, autotrade, dashboard, live; print('load ok')")
  if ($rc -ne 0) { throw 'new program failed to load' }
  Log 'checks passed'

  # swap
  Mirror $APP $PREV
  $stage = 'swap'
  StopRobot
  Mirror $src $APP
  Set-Content -Path (Join-Path $APP 'VERSION') -Value $want -Encoding ASCII
  [void](Native icacls.exe @($APP, '/reset', '/T', '/C', '/Q'))
  if ($env:TT_UPDATE_BREAK) { Set-Content -Path (Join-Path $APP 'tools\dashboard.py') -Value 'raise SystemExit(9)' -Encoding ASCII }   # test hook
  Start-ScheduledTask -TaskName $TASK
  if (Up 180) {
    Log "updated to $want"
    Note 'ok' $want ''
    $new = Join-Path $APP 'deploy\windows\update.ps1'
    if (Test-Path $new) { Copy-Item $new (Join-Path $BASE 'update.ps1') -Force }
  } else {
    Log 'new version did not start -> rollback'
    StopRobot
    Mirror $PREV $APP
    Start-ScheduledTask -TaskName $TASK
    $ok = Up 180
    Log ('rollback ' + $(if ($ok) { 'done' } else { 'FAILED' }))
    Note 'rollback' $want ''
    exit 2
  }
  Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
  exit 0
} catch {
  Log ('update stopped: ' + $_.Exception.Message)
  if ($stage -eq 'swap') {                      # half-copied program -> put the old one back
    try { StopRobot; Mirror $PREV $APP; Log 'old program restored' } catch { Log ('restore failed: ' + $_.Exception.Message) }
  }
  if ($stage -ne 'start') { Note 'fail' $want $_.Exception.Message }   # network hiccups before download: silent, next run retries
  if ((Get-ScheduledTask -TaskName $TASK -ErrorAction SilentlyContinue) -and -not (Up 6)) { Start-ScheduledTask -TaskName $TASK -ErrorAction SilentlyContinue }
  exit 1
}
