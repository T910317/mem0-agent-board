# 讓一台 Windows 也認圓桌的章（2026-12-24）：tools/ssh-ca-enroll.sh 的 Windows 版，只做「既有帳號用證登入」（權限表的 as-帳號）。
# 比喻：門上多裝一個只認櫃台印章的讀卡機；原本的鑰匙孔、鑰匙、住戶名單一樣都不動。
#
# 在「被連的那台 Windows」上用系統管理員身分執行（SSH 進去的管理員帳號也可以）。只用 CA 公鑰，不碰任何私鑰。
#
#   powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 check
#   powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 install  -Name w680 -Account claude-train -Ca ca_key.pub
#   powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 add-ca   -Ca new_ca.pub             換章第一步：新舊都認
#   powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 drop-ca  -Fingerprint SHA256:...    換章第二步：拿掉舊章
#   powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 drop-account -Account claude-train  不再讓這個帳號用證登入
#   powershell -ExecutionPolicy Bypass -File ssh-ca-enroll.ps1 rollback                            整個退回接入前
#
# 保證：
# - 不動 authorized_keys、administrators_authorized_keys、帳號、密碼、防火牆。
# - 改之前備份 sshd_config；sshd -t 檢查不過就放回去、不重啟。
# - Windows 的 sshd 要重啟才讀新設定。重啟交給 SYSTEM 的一次性排程做（自己的 SSH 斷線也不會做到一半）；
#   重啟後 sshd 沒起來，就自動放回舊設定再起一次。
# - 可以重複執行。已經在用別的 CA 就停手。
param(
  [Parameter(Position = 0)][ValidateSet('check', 'install', 'add-ca', 'drop-ca', 'drop-account', 'rollback')][string]$Action = 'check',
  [string]$Name, [string]$Account, [string]$Ca, [string]$Fingerprint
)
$ErrorActionPreference = 'Stop'
$Dir = Join-Path $env:ProgramData 'ssh'
$Config = Join-Path $Dir 'sshd_config'
$CaFile = Join-Path $Dir 'roundtable_ca.pub'
$PrincDir = Join-Path $Dir 'principals'
$Mark = '# roundtable-ssh-ca account'
$Begin = '# >>> roundtable-ssh-ca (ssh-ca-enroll.ps1) >>>'
$End = '# <<< roundtable-ssh-ca <<<'
$CaRef = '__PROGRAMDATA__/ssh/roundtable_ca.pub'
$PrincRef = '__PROGRAMDATA__/ssh/principals/%u'
$TaskName = 'roundtable-sshd-restart'
$Pending = Join-Path $Dir 'roundtable-restart-pending'   # 設定寫了、還沒確認 sshd 讀進去；有它在，重跑時一定會再重啟
$Latin1 = [Text.Encoding]::GetEncoding(28591)   # 一個位元組對一個字：別人寫的註解不管什麼編碼都原樣留著

function Die($m) { [Console]::Error.WriteLine("x $m"); exit 1 }
trap { [Console]::Error.WriteLine("x $($_.Exception.Message)"); exit 1 }

function Read-Raw($p) { [IO.File]::ReadAllText($p, $Latin1) }
function Write-Raw($p, $t) { [IO.File]::WriteAllText($p, $t, $Latin1) }

# 執行外部程式，收輸出與結束碼。stderr 有字不算失敗，看結束碼。
function Run($exe, [string[]]$argv) {
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { $out = & $exe @argv 2>&1 | ForEach-Object { "$_" } } finally { $ErrorActionPreference = $old }
  [pscustomobject]@{ Code = $LASTEXITCODE; Out = @($out) }
}

# 只有 SYSTEM 和管理員能改：sshd 會檢查，別人寫得到的主體檔它不收
function Lock-Acl($p) {
  $grant = if (Test-Path $p -PathType Container) { '(OI)(CI)F' } else { 'F' }
  $r = Run 'icacls.exe' @($p, '/setowner', '*S-1-5-32-544')
  if ($r.Code -ne 0) { throw "設定擁有者失敗：$p" }
  $r = Run 'icacls.exe' @($p, '/reset')   # 先清掉別人另外加的權限，下面才真的只剩兩個
  if ($r.Code -ne 0) { throw "清除舊權限失敗：$p" }
  $r = Run 'icacls.exe' @($p, '/inheritance:r', '/grant:r', "*S-1-5-18:$grant", "*S-1-5-32-544:$grant")
  if ($r.Code -ne 0) { throw "設定權限失敗：$p" }
}

function Get-Sshd {
  $svc = Get-CimInstance Win32_Service -Filter "Name='sshd'"
  if (-not $svc) { throw '這台沒有 OpenSSH 伺服器（sshd 服務）' }
  if ($svc.PathName -match '^"([^"]+)"') { return $Matches[1] }
  return ($svc.PathName -split '\s+-')[0].Trim()
}
function Get-Keygen { $k = Join-Path (Split-Path (Get-Sshd)) 'ssh-keygen.exe'; if (Test-Path $k) { $k } else { 'ssh-keygen.exe' } }

function Get-Fp([string]$line) {
  $t = [IO.Path]::GetTempFileName()
  try {
    Write-Raw $t "$line`n"
    $r = Run (Get-Keygen) @('-lf', $t)
    if ($r.Code -ne 0 -or "$($r.Out[0])" -notmatch '(SHA256:\S+)') { throw 'ssh-keygen 讀不懂這個 CA 公鑰' }
    return $Matches[1]
  } finally { Remove-Item $t -Force }
}
function Get-CaLines { if (Test-Path $CaFile) { @((Read-Raw $CaFile) -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s*#' }) } else { @() } }

function Read-Ca($p) {
  if (-not $p -or -not (Test-Path $p -PathType Leaf)) { throw '找不到 CA 公鑰檔（-Ca 要給 ca_key.pub 的路徑）' }
  $t = Read-Raw $p
  if ($t -match 'PRIVATE KEY|b3BlbnNzaC1rZXktdjE') { throw '這看起來是私鑰！只能放 CA 的公鑰（內容沒有印出來）' }
  $l = @($t -split "`r?`n" | Where-Object { $_.Trim() -and $_ -notmatch '^\s*#' })
  if ($l.Count -ne 1 -or $l[0] -notmatch '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521))\s+[A-Za-z0-9+/=]+(\s.*)?$') { throw 'CA 公鑰檔要剛好一行 SSH 公鑰' }
  return $l[0].Trim()
}

function Assert-Admin {
  $p = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
  if (-not $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw '要用系統管理員身分執行' }
}

function Assert-Account($a) {
  if ($a -cnotmatch '^[a-z_][a-z0-9_-]{0,31}$') { throw '-Account 寫法不對（小寫英數、底線、減號）' }
  if ($a -in 'administrator', 'system', 'root', 'claude-ro', 'claude-rw') { throw "這個帳號不開放：$a" }
}

# 拿掉我們管的那一段。標記不成對就停手，不猜。
function Strip-Block([string]$t) {
  $b = [regex]::Matches($t, [regex]::Escape($Begin)).Count; $e = [regex]::Matches($t, [regex]::Escape($End)).Count
  if ($b -eq 0 -and $e -eq 0) { return $t }
  if ($b -ne 1 -or $e -ne 1 -or $t.IndexOf($Begin) -gt $t.IndexOf($End)) { throw 'sshd_config 裡 roundtable-ssh-ca 的標記行不成對（有人手動改過），請先整理好再跑' }
  return [regex]::Replace($t, '(?s)' + [regex]::Escape($Begin) + '.*?' + [regex]::Escape($End) + '\r?\n?', '')
}

function Restart-Sshd($backup) {
  $result = Join-Path $Dir "roundtable-restart-$([guid]::NewGuid().ToString('N')).txt"
  # sshd 沒起來就放回備份再起一次。路徑都是這支自己組的，用單引號包好。
  $q = { param($s) "'" + ($s -replace "'", "''") + "'" }
  $code = @"
`$ErrorActionPreference='Stop'
`$before=(Get-CimInstance Win32_Service -Filter "Name='sshd'").ProcessId
function Up { for(`$i=0;`$i -lt 20;`$i++){ if((Get-Service sshd).Status -eq 'Running'){ Start-Sleep 2; if((Get-Service sshd).Status -eq 'Running'){return `$true} }; Start-Sleep 1 }; return `$false }
try { Restart-Service sshd -Force } catch {}
if ((Up) -and (Get-CimInstance Win32_Service -Filter "Name='sshd'").ProcessId -ne `$before) { `$r='OK' } else {
  [IO.File]::WriteAllBytes($(& $q $Config), [IO.File]::ReadAllBytes($(& $q $backup)))
  try { Start-Service sshd } catch {}
  if (Up) { `$r='ROLLED_BACK' } else { `$r='DOWN' }
}
[IO.File]::WriteAllText($(& $q $result), `$r)
"@
  $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
  $act = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Argument "-NoProfile -NonInteractive -EncodedCommand $enc"
  $script:TaskStarted = $false
  $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
  Register-ScheduledTask -TaskName $TaskName -Action $act -Settings $set -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
  try {
    Start-ScheduledTask -TaskName $TaskName; $script:TaskStarted = $true
    $sw = [Diagnostics.Stopwatch]::StartNew(); $r = ''
    while ($sw.Elapsed.TotalSeconds -lt 120 -and -not $r) {
      Start-Sleep 1
      if (Test-Path $result) { try { $r = [IO.File]::ReadAllText($result) } catch {} }
    }
  } finally {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Remove-Item $result -Force -ErrorAction SilentlyContinue
  }
  if ($r -ne 'OK') { throw "重啟 sshd 的結果是「$(if ($r) { $r } else { '等不到回報' })」（ROLLED_BACK＝已放回舊設定、sshd 正常；DOWN＝sshd 沒起來，請到這台螢幕前看）" }
}

# 寫入新的 sshd_config：備份 → 寫 → sshd -t → 重啟。任何一步不過都放回去。
function Set-Config([string]$new, [string]$tag) {
  $old = [IO.File]::ReadAllBytes($Config)
  if ($new -ceq $Latin1.GetString($old) -and -not (Test-Path $Pending)) { Write-Output 'OK sshd_config 不用改，沒有重啟'; return }
  $bk = "$Config.bak-roundtable-$tag-$(Get-Date -Format yyyyMMdd-HHmmss-fff)"
  [IO.File]::WriteAllBytes($bk, $old); Lock-Acl $bk
  Write-Output "OK 備份 $bk"
  Write-Raw $Pending 'x'
  try {
    Write-Raw $Config $new
    $t = Run (Get-Sshd) @('-t', '-f', $Config)
    if ($t.Code -ne 0) { throw "sshd 檢查不過，已放回原設定、沒有重啟：$($t.Out -join ' ')" }
  } catch { [IO.File]::WriteAllBytes($Config, $old); Remove-Item $Pending -Force; throw }
  $script:TaskStarted = $false
  try { Restart-Sshd $bk } catch {
    # 重啟的排程根本沒開始：放回舊設定。已經開始的話它自己會收尾，這裡不搶著改
    if (-not $script:TaskStarted) { [IO.File]::WriteAllBytes($Config, $old) }
    throw
  }
  Remove-Item $Pending -Force
  Write-Output 'OK sshd 已重啟並確認在跑'
}

function Show-Check {
  $v = Run (Join-Path (Split-Path (Get-Sshd)) 'ssh.exe') @('-V'); Write-Output "openssh=$($v.Out -join ' ')"
  Write-Output "sshd=$((Get-Service sshd).Status) path=$(Get-Sshd)"
  Write-Output "enrolled=$((Read-Raw $Config).Contains($Begin))"
  Write-Output "ca_trusted=$((Get-CaLines | ForEach-Object { Get-Fp $_ }) -join ',')"
  if (Test-Path $PrincDir) {
    foreach ($f in Get-ChildItem $PrincDir -File) { Write-Output "account_as=$($f.Name) principals=$((@(Get-Content $f.FullName | Where-Object { $_ -notmatch '^#' })) -join ',')" }
  }
  $ak = Join-Path $Dir 'administrators_authorized_keys'
  if (Test-Path $ak) { Write-Output "longlived_admin_keys=$(@(Get-Content $ak | Where-Object { $_.Trim() -and $_ -notmatch '^\s*#' }).Count)" }
}

if (-not (Test-Path $Config)) { Die "找不到 $Config" }
Assert-Admin
switch ($Action) {
  'check' { Show-Check }
  'install' {
    if ($Name -cnotmatch '^[a-z0-9][a-z0-9.-]{0,62}$') { throw '-Name 要是權限表上這台的名字（小寫英數、點、減號）' }
    Assert-Account $Account
    $u = Get-LocalUser -Name $Account -ErrorAction SilentlyContinue
    if (-not $u -or -not $u.Enabled) { throw "這台沒有啟用中的本機帳號 $Account" }
    $line = Read-Ca $Ca; $fp = Get-Fp $line
    $rest = Strip-Block (Read-Raw $Config)
    if ($rest -match '(?im)^\s*"?(TrustedUserCAKeys|AuthorizedPrincipalsFile|AuthorizedPrincipalsCommand)"?[\s=]+(?!"?none\b)') { throw "這台已經設了別的 $($Matches[1])，這支不去蓋它" }
    if ($rest -match '(?im)^\s*"?Include"?[\s=]') { throw '這台的 sshd_config 有 Include，請人先看過片段裡沒有放寬設定再接' }
    $old = Join-Path $PrincDir $Account
    if ((Test-Path $old) -and (Get-Content $old -TotalCount 1) -ne $Mark) { throw "$old 是別人放的檔案，這支不去蓋它" }
    if ((Test-Path $PrincDir) -and @(Get-ChildItem $PrincDir -File | Where-Object { @(Get-Content $_.FullName)[-1] -cne "$($_.Name)@$Name" -and $_.Name -ne $Account }).Count) { throw '這台之前用別的 -Name 接過，先 rollback 再接' }

    # 沒接入卻留著章檔＝上次做到一半剩下的：只放這次給的這顆，不讓舊章偷偷復活
    if ($rest -ceq (Read-Raw $Config)) { Write-Raw $CaFile "$line`n" }
    elseif (-not @(Get-CaLines | Where-Object { (Get-Fp $_) -ceq $fp }).Count) { throw '這台已經接在別顆章上。要換章請用 add-ca，測通再 drop-ca' }
    Lock-Acl $CaFile
    New-Item -ItemType Directory -Force $PrincDir | Out-Null; Lock-Acl $PrincDir
    Write-Raw $old "$Mark`n$Account@$Name`n"; Lock-Acl $old

    $nl = if ($rest.Contains("`r`n")) { "`r`n" } else { "`n" }
    $block = @($Begin, "TrustedUserCAKeys $CaRef", "AuthorizedPrincipalsFile $PrincRef", $End) -join $nl
    Set-Config ($block + $nl + $rest) 'install'    # 放最前面：一定在所有 Match 區塊之前
    Write-Output "OK 接入完成：$Account 可以用主體 $Account@$Name 的證登入。現在認的章：$((Get-CaLines | ForEach-Object { Get-Fp $_ }) -join ',')"
    try { $adm = @(Get-LocalGroupMember -SID 'S-1-5-32-544' | Where-Object { $_.SID -eq $u.SID }).Count }
    catch { $adm = 0; Write-Output "! 查不出 $Account 是不是系統管理員，請自己確認；是的話權限表只給信得過的身分" }
    if ($adm) { Write-Output "! $Account 是這台的系統管理員，拿到證的人就有管理員權限，權限表只給信得過的身分" }
  }
  'add-ca' {
    if (-not (Get-CaLines).Count) { throw '這台還沒接入，先跑 install' }
    $line = Read-Ca $Ca; $fp = Get-Fp $line
    if (-not @(Get-CaLines | Where-Object { (Get-Fp $_) -ceq $fp }).Count) { Write-Raw $CaFile (((@(Get-CaLines) + $line) -join "`n") + "`n"); Lock-Acl $CaFile }
    Write-Output "OK 現在認的章：$((Get-CaLines | ForEach-Object { Get-Fp $_ }) -join ',')"
  }
  'drop-ca' {
    $keep = @(Get-CaLines | Where-Object { (Get-Fp $_) -cne $Fingerprint })
    if ($keep.Count -eq @(Get-CaLines).Count) { throw '名單裡沒有這顆章' }
    if (-not $keep.Count) { throw '這是最後一顆章，不能拿掉；整個不要了請用 rollback' }
    Write-Raw $CaFile (($keep -join "`n") + "`n"); Lock-Acl $CaFile
    Write-Output "OK 現在認的章：$((Get-CaLines | ForEach-Object { Get-Fp $_ }) -join ',')"
  }
  'drop-account' {
    Assert-Account $Account
    $f = Join-Path $PrincDir $Account
    if (-not (Test-Path $f)) { throw "$Account 本來就沒開" }
    if ((Get-Content $f -TotalCount 1) -ne $Mark) { throw "$f 是別人放的檔案，這支不碰" }
    Remove-Item $f -Force; Write-Output "OK $Account 不再能用證登入（它原本的鑰匙沒動）"
  }
  'rollback' {
    # 先拿掉主體檔：就算後面重啟失敗，證也已經登不進來
    if (Test-Path $PrincDir) {
      foreach ($f in Get-ChildItem $PrincDir -File) { if ((Get-Content $f.FullName -TotalCount 1) -eq $Mark) { Remove-Item $f.FullName -Force } }
    }
    if (Test-Path $CaFile) { Remove-Item $CaFile -Force }   # 章也先拿掉，同樣不等重啟
    Set-Config (Strip-Block (Read-Raw $Config)) 'rollback'
    if ((Test-Path $PrincDir) -and -not (Get-ChildItem $PrincDir)) { Remove-Item $PrincDir -Force }
    Write-Output 'OK 已退回接入前；別人的設定和鑰匙都沒動'
  }
}
exit 0
