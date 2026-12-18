# 추세추종 자동매매 — 윈도우 PC 설치·업데이트(같은 줄을 다시 실행하면 업데이트)
#
#   PowerShell 창에 이 한 줄을 붙여 넣고 Enter:
#     irm https://raw.githubusercontent.com/namnyange-prog/trend-terminal/main/deploy/windows/install.ps1 | iex
#
# 하는 일
#   1) 코드 받기(C:\TrendTerminal\app)  2) 전용 파이썬·패키지(C:\TrendTerminal\python)  3) 설정 폴더(C:\TrendTerminal\autotrade, 키는 여기만)
#   4) 터미널 비밀번호  5) 잠자기 끄기·업데이트 재부팅 시간·시계 맞추기  6) 컴퓨터가 켜지면 자동 시작(작업 스케줄러, 로그인 전에도)
#   7) 바탕화면 바로가기  8) (원하면) 휴대폰에서 보기 — Tailscale(내 기기끼리만 연결)
#   + 자동 업데이트: 매일 16:20·20:20에 시험을 통과한 새 버전(stable)이 있으면 스스로 바꿈(update.ps1). 다시 실행할 필요 없음
#
# 지우기:   $env:TT_UNINSTALL=1; irm (위 주소) | iex      (설정·기록 폴더는 남김)
# 이 저장소는 공개입니다. 키·계좌번호는 이 파일이 아니라 터미널 '연결·설정' 탭으로 넣습니다.
& {
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$env:PYTHONUTF8 = '1'; $env:PYTHONIOENCODING = 'utf-8'

$URL   = 'https://raw.githubusercontent.com/namnyange-prog/trend-terminal/main/deploy/windows/install.ps1'
$REPO  = 'namnyange-prog/trend-terminal'
$ZIP   = "https://codeload.github.com/$REPO/zip/refs/heads/main"
$PYVER = '3.12.10'
$PYURL = "https://www.nuget.org/api/v2/package/python/$PYVER"     # 설치 프로그램 없이 풀기만 하는 공식 파이썬 묶음(NuGet)
$TSURL = 'https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe'
$BASE  = if ($env:TT_BASE) { $env:TT_BASE } else { 'C:\TrendTerminal' }
$APP   = Join-Path $BASE 'app'
$AH    = Join-Path $BASE 'autotrade'
$TASK  = 'TrendTerminal'
$UTASK = 'TrendTerminal-Update'
$PORT  = 8787
$CI    = [bool]$env:TT_CI

function Step($m) { Write-Host ''; Write-Host "▶ $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "  ✓ $m" -ForegroundColor Green }
function Warn($m) { Write-Host "  ! $m" -ForegroundColor Yellow }
function Say($m)  { Write-Host "  $m" }
function Ask($q)  { if ($CI) { return $false }; $a = Read-Host "  $q (Y/N)"; return ($a -match '^\s*[yYㅛ]') }
function Run($exe, [string[]]$argv, $what) {
  & $exe @argv
  if ($LASTEXITCODE -ne 0) { throw "$what 실패(코드 $LASTEXITCODE)" }
}
function Quiet($exe, [string[]]$argv) {      # 오류 글자가 나와도 멈추지 않고 조용히(윈도우 PowerShell 5.1 대비)
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { & $exe @argv 2>&1 | Out-Null } catch {} finally { $ErrorActionPreference = $old; $global:LASTEXITCODE = 0 }
}
function StopRobot {
  if (Get-ScheduledTask -TaskName $TASK -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName $TASK -ErrorAction SilentlyContinue }
  $pat = '*' + $BASE + '*'
  Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like $pat } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 2
}

Write-Host ''
Write-Host '==============================================' -ForegroundColor Cyan
Write-Host '   추세추종 자동매매 — 윈도우 PC 설치' -ForegroundColor Cyan
Write-Host '==============================================' -ForegroundColor Cyan

# 0) 관리자 권한(없으면 관리자 창으로 다시 열기)
$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  Say '관리자 권한이 필요합니다. 잠시 뒤 뜨는 창에서 [예]를 누르면 새 창에서 이어서 설치합니다.'
  Start-Process powershell.exe -Verb RunAs -ArgumentList @('-NoExit', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', "irm $URL | iex")
  return
}
if (-not [Environment]::Is64BitOperatingSystem) { Warn '64비트 윈도우에서만 됩니다.'; return }

# 지우기
if ($env:TT_UNINSTALL) {
  Step '자동매매 지우기'
  StopRobot
  Unregister-ScheduledTask -TaskName $TASK -Confirm:$false -ErrorAction SilentlyContinue
  Unregister-ScheduledTask -TaskName $UTASK -Confirm:$false -ErrorAction SilentlyContinue
  Remove-Item (Join-Path $BASE 'update.ps1'), (Join-Path $BASE 'app.prev') -Recurse -Force -ErrorAction SilentlyContinue
  $ts = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
  if (Test-Path $ts) { Quiet $ts @('serve', '--http=80', 'off') }
  Remove-Item (Join-Path ([Environment]::GetFolderPath('CommonDesktopDirectory')) '자동매매 터미널.url') -ErrorAction SilentlyContinue
  Remove-Item $APP, (Join-Path $BASE 'python'), (Join-Path $BASE 'venv') -Recurse -Force -ErrorAction SilentlyContinue
  Ok "지웠습니다. 설정·기록은 $AH 에 남겨 두었습니다(필요 없으면 직접 지우세요)."
  $env:TT_UNINSTALL = $null
  return
}

try {
  # 장중이면 확인(업데이트하는 1~2분 동안 손절 감시가 멈춤)
  $kst = [TimeZoneInfo]::ConvertTimeBySystemTimeZoneId([DateTime]::UtcNow, 'Korea Standard Time')
  $hm = $kst.Hour * 60 + $kst.Minute
  $running = [bool](Get-ScheduledTask -TaskName $TASK -ErrorAction SilentlyContinue)
  if ($running -and $kst.DayOfWeek -ne 'Saturday' -and $kst.DayOfWeek -ne 'Sunday' -and $hm -ge 510 -and $hm -le 940) {
    Warn '지금은 장 시간(08:30~15:40)입니다. 업데이트하는 1~2분 동안 손절 감시가 멈춥니다.'
    if (-not $CI -and -not (Ask '그래도 지금 할까요?')) { Say '취소했습니다. 장 마감 뒤에 다시 실행하세요.'; return }
  }

  # 1) 폴더·권한: 코드는 읽기만, 설정·기록은 실행 계정(LOCAL SERVICE)만 쓰기
  Step '1/8 폴더 만들기'
  New-Item -ItemType Directory -Force -Path $BASE, $AH | Out-Null
  Run icacls.exe @($BASE, '/inheritance:r', '/grant:r', '*S-1-5-32-544:(OI)(CI)F', '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-545:(OI)(CI)RX', '*S-1-5-19:(OI)(CI)RX', '/Q') '폴더 권한'
  Run icacls.exe @($AH, '/inheritance:r', '/grant:r', '*S-1-5-32-544:(OI)(CI)F', '*S-1-5-18:(OI)(CI)F', '*S-1-5-19:(OI)(CI)M', '/Q') '설정 폴더 권한'
  Ok $BASE

  # 2) 코드
  Step '2/8 프로그램 받기'
  StopRobot
  $VER = 'local'
  if ($env:TT_SRC) { $src = $env:TT_SRC }
  else {
    $tmp = Join-Path $env:TEMP ('tt-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    try {      # 시험(윈도우 설치 시험)을 통과한 버전(stable). 못 읽으면 최신(main)
      $VER = (Invoke-RestMethod -Uri "https://api.github.com/repos/$REPO/commits/stable" -Headers @{ 'User-Agent' = 'trend-terminal-installer' } -TimeoutSec 30).sha
      if ($VER) { $ZIP = "https://codeload.github.com/$REPO/zip/$VER" } else { $VER = 'main' }
    } catch { $VER = 'main' }
    Invoke-WebRequest -Uri $ZIP -OutFile (Join-Path $tmp 'src.zip') -UseBasicParsing
    Expand-Archive -Path (Join-Path $tmp 'src.zip') -DestinationPath $tmp -Force
    $src = (Get-ChildItem $tmp -Directory | Select-Object -First 1).FullName
  }
  & robocopy.exe $src $APP /MIR /XD .git trend_data __pycache__ .venv node_modules /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { throw "프로그램 복사 실패(robocopy $LASTEXITCODE)" }
  $global:LASTEXITCODE = 0
  if (-not (Test-Path (Join-Path $APP 'tools\autotrade.py'))) { throw '프로그램 파일이 없습니다' }
  Set-Content -Path (Join-Path $APP 'VERSION') -Value $VER -Encoding ASCII
  Ok "$APP (버전 $($VER.Substring(0, [Math]::Min(7, $VER.Length))))"

  # 3) 파이썬: 이 프로그램 전용(C:\TrendTerminal\python). 컴퓨터에 깔린 다른 파이썬과 섞이지 않음
  Step '3/8 파이썬 준비(처음엔 몇 분)'
  $PYDIR = Join-Path $BASE 'python'
  $py = Join-Path $PYDIR 'python.exe'
  $ver = $null
  if (Test-Path $py) { $ver = (& $py -c "import sys;print('%d.%d.%d' % sys.version_info[:3])") }
  if ($ver -ne $PYVER) {
    Say "파이썬 $PYVER 내려받는 중…"
    $tmp2 = Join-Path $env:TEMP ('tt-py-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $tmp2 | Out-Null
    Invoke-WebRequest -Uri $PYURL -OutFile (Join-Path $tmp2 'py.zip') -UseBasicParsing
    Expand-Archive -Path (Join-Path $tmp2 'py.zip') -DestinationPath (Join-Path $tmp2 'x') -Force
    if (-not (Test-Path (Join-Path $tmp2 'x\tools\python.exe'))) { throw '파이썬 묶음 형식이 예상과 다릅니다' }
    if (Test-Path $PYDIR) { Remove-Item $PYDIR -Recurse -Force }
    Move-Item (Join-Path $tmp2 'x\tools') $PYDIR
    Remove-Item $tmp2 -Recurse -Force -ErrorAction SilentlyContinue
    $ver = (& $py -c "import sys;print('%d.%d.%d' % sys.version_info[:3])")
    if ($ver -ne $PYVER) { throw "파이썬 확인 실패($ver)" }
  }
  Run icacls.exe @($PYDIR, '/reset', '/T', '/C', '/Q') '파이썬 폴더 권한'     # 임시 폴더에서 옮겨 온 파일은 그 권한을 달고 오므로 C:\TrendTerminal 권한으로
  Run $py @('-m', 'pip', 'install', '-q', '--disable-pip-version-check', '--no-warn-script-location', '--upgrade', 'pip') 'pip 업데이트'
  Run $py @('-m', 'pip', 'install', '-q', '--disable-pip-version-check', '--no-warn-script-location', '-r', (Join-Path $APP 'requirements.txt')) '패키지 설치'
  Remove-Item (Join-Path $BASE 'venv') -Recurse -Force -ErrorAction SilentlyContinue
  $vpy = $py
  Ok "파이썬 $ver · 패키지 설치됨"

  # 4) 설정 파일·비밀번호
  Step '4/8 설정 파일·터미널 비밀번호'
  $envf = Join-Path $AH '.env'
  if (-not (Test-Path $envf)) { Copy-Item (Join-Path $APP 'deploy\autotrade.env.example') $envf; Ok '빈 설정 파일 만듦(키는 터미널에서 넣습니다)' }
  else { Ok '기존 설정 유지' }
  $env:AUTOTRADE_HOME = $AH
  $NEWPW = $null
  $authf = Join-Path $AH 'dashboard.json'
  if (-not (Test-Path $authf) -or (Ask '터미널 비밀번호를 새로 만들까요? 잊어버렸을 때만 Y')) {
    $out = & $vpy -X utf8 (Join-Path $APP 'tools\dashboard.py') password
    foreach ($l in $out) { if ($l -match '^새 비밀번호: (.+)$') { $NEWPW = $Matches[1].Trim() } }
    if (-not $NEWPW) { throw '비밀번호 만들기 실패' }
    Ok '새 비밀번호 만듦(맨 아래에 한 번만 보여 드립니다)'
  } else { Ok '기존 비밀번호 유지' }

  # 5) 꺼지지 않게: 잠자기·덮개, 윈도우 업데이트 재부팅은 16~22시에만(한국 장·미국 장 피함), 시계 자주 맞추기
  Step '5/8 컴퓨터가 잠들지 않게 설정'
  foreach ($a in @(@('/change', 'standby-timeout-ac', '0'), @('/change', 'hibernate-timeout-ac', '0'),
                   @('/setacvalueindex', 'SCHEME_CURRENT', 'SUB_BUTTONS', 'LIDACTION', '0'), @('/setactive', 'SCHEME_CURRENT'))) {
    Quiet powercfg.exe $a
  }
  Ok '전원 연결 시 잠자기·최대 절전 끔, 노트북 덮개를 닫아도 켜져 있음'
  try {
    $k = 'HKLM:\SOFTWARE\Microsoft\WindowsUpdate\UX\Settings'
    if (-not (Test-Path $k)) { New-Item -Path $k -Force | Out-Null }
    Set-ItemProperty -Path $k -Name ActiveHoursStart -Value 22 -Type DWord
    Set-ItemProperty -Path $k -Name ActiveHoursEnd -Value 16 -Type DWord
    Set-ItemProperty -Path $k -Name SmartActiveHoursState -Value 0 -Type DWord
    Ok '윈도우 업데이트 재부팅은 16~22시에만(한국 장·미국 장을 피함, 재부팅돼도 저절로 다시 켜짐)'
  } catch { Warn '업데이트 사용 시간 설정은 건너뜀' }
  try {
    if (-not (Get-CimInstance Win32_ComputerSystem).PartOfDomain) {
      Set-Service w32time -StartupType Automatic
      Start-Service w32time -ErrorAction SilentlyContinue
      Quiet w32tm.exe @('/config', '/manualpeerlist:time.windows.com,0x9 time.google.com,0x9', '/syncfromflags:manual', '/update')
      Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\TimeProviders\NtpClient' -Name SpecialPollInterval -Value 3600 -Type DWord
      Restart-Service w32time -ErrorAction SilentlyContinue
      Quiet w32tm.exe @('/resync', '/nowait')
      Ok '시계를 1시간마다 인터넷 시간에 맞춤'
    }
  } catch { Warn '시계 설정은 건너뜀' }
  $global:LASTEXITCODE = 0

  # 6) 자동 시작(로그인 안 해도, 재부팅 뒤에도). 실행 계정은 권한이 작은 LOCAL SERVICE
  Step '6/8 컴퓨터가 켜지면 자동 시작'
  $svc = (New-Object Security.Principal.SecurityIdentifier 'S-1-5-19').Translate([Security.Principal.NTAccount]).Value
  $act = New-ScheduledTaskAction -Execute $py -Argument ('-X utf8 "' + (Join-Path $APP 'tools\winrun.py') + '"') -WorkingDirectory $APP
  $trg = @((New-ScheduledTaskTrigger -AtStartup),
           (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 5)))
  $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew `
           -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -Priority 4
  $pri = New-ScheduledTaskPrincipal -UserId $svc -LogonType ServiceAccount -RunLevel Limited
  Register-ScheduledTask -TaskName $TASK -Action $act -Trigger $trg -Settings $set -Principal $pri -Force `
    -Description '추세추종 자동매매 실행기 + 터미널(C:\TrendTerminal). 끄려면 이 작업을 사용 안 함으로.' | Out-Null
  Start-ScheduledTask -TaskName $TASK
  $up = $false
  for ($i = 0; $i -lt 60; $i++) {
    Start-Sleep -Seconds 2
    try { Invoke-WebRequest -Uri "http://127.0.0.1:$PORT/api/me" -UseBasicParsing -TimeoutSec 3 | Out-Null; $up = $true; break } catch {}
  }
  if ($up) { Ok '자동매매 로봇과 터미널이 켜졌습니다' }
  else {
    $info = Get-ScheduledTaskInfo -TaskName $TASK -ErrorAction SilentlyContinue
    Warn ("터미널이 아직 안 뜹니다(작업 결과 코드 $($info.LastTaskResult)). 아래 기록을 사진으로 보여 주세요.")
    foreach ($n in 'svc-runner.log', 'svc-dashboard.log', 'svc-autotrade.log') {
      $f = Join-Path $AH "data\logs\$n"
      if (Test-Path $f) { Say "--- $n"; Get-Content $f -Tail 15 | ForEach-Object { Say $_ } }
    }
    if ($CI) { throw '터미널이 뜨지 않음' }
  }

  # 6-2) 자동 업데이트(SYSTEM 계정, 매일 16:20·20:20 — 한국 장 끝난 뒤·미국 장 열기 전)
  Copy-Item (Join-Path $APP 'deploy\windows\update.ps1') (Join-Path $BASE 'update.ps1') -Force
  $uact = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + (Join-Path $BASE 'update.ps1') + '"')
  $kz = [TimeZoneInfo]::FindSystemTimeZoneById('Korea Standard Time')
  $kd = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $kz).Date
  $utrg = @(foreach ($h in 16.33, 20.33) {      # 한국 시각 16:20·20:20을 이 컴퓨터 시간대로
    New-ScheduledTaskTrigger -Daily -At ([TimeZoneInfo]::ConvertTime([DateTime]::SpecifyKind($kd.AddHours($h), 'Unspecified'), $kz, [TimeZoneInfo]::Local))
  })
  $uset = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew `
            -ExecutionTimeLimit (New-TimeSpan -Hours 1)
  $upri = New-ScheduledTaskPrincipal -UserId 'S-1-5-18' -LogonType ServiceAccount -RunLevel Highest
  Register-ScheduledTask -TaskName $UTASK -Action $uact -Trigger $utrg -Settings $uset -Principal $upri -Force `
    -Description '추세추종 자동매매 자동 업데이트(시험 통과 버전만, 실패하면 이전 버전으로 되돌림)' | Out-Null
  Ok '자동 업데이트 켬(매일 16:20·20:20, 시험을 통과한 버전만)'

  # 7) 바로가기
  Step '7/8 바탕화면 바로가기'
  $lnk = Join-Path ([Environment]::GetFolderPath('CommonDesktopDirectory')) '자동매매 터미널.url'
  Set-Content -Path $lnk -Value "[InternetShortcut]`r`nURL=http://127.0.0.1:$PORT/`r`n" -Encoding ASCII
  Ok '바탕화면에 [자동매매 터미널]'

  # 8) 휴대폰(Tailscale: 내 기기끼리만 이어 주는 무료 앱. 인터넷에 공개되지 않음)
  Step '8/8 휴대폰에서 보기'
  $PHONE = $null
  $ts = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
  $want = $false
  if ($env:TT_NO_PHONE -or $CI) { Say '건너뜀' }
  elseif (Test-Path $ts) { $want = $true }
  else { $want = Ask '휴대폰에서도 터미널을 보시겠어요? (무료 앱 Tailscale 설치)' }
  if ($want) {
    if (-not (Test-Path $ts)) {
      if (Get-Command winget -ErrorAction SilentlyContinue) {
        & winget install --id Tailscale.Tailscale -e --silent --accept-package-agreements --accept-source-agreements | Out-Null
      }
      if (-not (Test-Path $ts)) {
        Say 'Tailscale 설치 창이 뜨면 [Install]을 누르세요.'
        $texe = Join-Path $env:TEMP 'tailscale-setup.exe'
        Invoke-WebRequest -Uri $TSURL -OutFile $texe -UseBasicParsing
        Start-Process -FilePath $texe -Wait
      }
    }
    if (-not (Test-Path $ts)) { Warn 'Tailscale 설치를 확인하지 못했습니다. 나중에 이 한 줄을 다시 실행하세요.' }
    else {
      $st = $null
      for ($i = 0; $i -lt 15; $i++) { try { $st = (& $ts status --json | Out-String | ConvertFrom-Json); break } catch { Start-Sleep 2 } }
      if (-not $st -or $st.BackendState -ne 'Running') {
        Say '인터넷 창이 열리면 구글(또는 애플·MS) 계정으로 로그인하세요. 안 열리면 아래 주소를 복사해 여세요.'
        & $ts up
        $st = (& $ts status --json | Out-String | ConvertFrom-Json)
      }
      if ($st -and $st.BackendState -eq 'Running') {
        & $ts serve --bg --http=80 "127.0.0.1:$PORT"
        $dns = ([string]$st.Self.DNSName).TrimEnd('.')
        $PHONE = 'http://' + ($dns.Split('.')[0])
        Ok "휴대폰 연결 준비 끝 ($PHONE)"
      } else { Warn 'Tailscale 로그인을 확인하지 못했습니다. 로그인한 뒤 이 한 줄을 다시 실행하세요.' }
    }
  }
  $global:LASTEXITCODE = 0

  Write-Host ''
  Write-Host '==============================================' -ForegroundColor Green
  Write-Host '  ✓ 설치 끝' -ForegroundColor Green
  Write-Host '==============================================' -ForegroundColor Green
  Say "이 컴퓨터에서:  바탕화면 [자동매매 터미널]  (http://127.0.0.1:$PORT)"
  if ($PHONE) {
    Say "휴대폰에서:     $PHONE"
    Say '                (휴대폰에도 Tailscale 앱을 깔고 같은 계정으로 로그인한 뒤 위 주소)'
  }
  if ($NEWPW) {
    if ($CI) { Say '비밀번호:       (시험 실행이라 숨김)' }
    else {
      Write-Host "  비밀번호:       $NEWPW" -ForegroundColor Yellow
      Say '                ↑ 지금 한 번만 보입니다. 꼭 적어 두세요.'
    }
  }
  Say ''
  Say '다음: 터미널 [연결·설정] 탭에서 키를 넣고 버튼을 위에서부터 누르세요.'
  Say '이 창은 닫아도 됩니다. 로봇은 뒤에서 계속 돕니다.'
}
catch {
  Write-Host ''
  Write-Host "  ✗ 설치가 멈췄습니다: $($_.Exception.Message)" -ForegroundColor Red
  Write-Host '    이 창을 사진으로 찍어 보여 주세요. 같은 한 줄을 다시 실행해도 안전합니다.' -ForegroundColor Red
  if ($CI) { throw }
}
}
