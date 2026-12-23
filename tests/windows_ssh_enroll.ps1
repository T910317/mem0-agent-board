# 在拋棄式的 Windows 上對真的 sshd 演練 tools/ssh-ca-enroll.ps1（只給 GitHub Actions 跑，會建帳號、改 sshd）。
if ($env:GITHUB_ACTIONS -ne 'true') { throw '只在 GitHub Actions 的拋棄式機器上跑' }
$ErrorActionPreference = 'Stop'
$script = (Resolve-Path "$PSScriptRoot\..\tools\ssh-ca-enroll.ps1").Path
$w = 'C:\rt'; New-Item -ItemType Directory -Force $w | Out-Null
$fails = 0
function Ok($what, $cond, $detail = '') { if ($cond) { Write-Host "PASS $what" } else { Write-Host "FAIL $what $detail"; $script:fails++ } }

if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) { Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0 | Out-Null }
Start-Service sshd
$cfg = 'C:\ProgramData\ssh\sshd_config'
1..20 | ForEach-Object { if (-not (Test-Path $cfg)) { Start-Sleep 1 } }
$ErrorActionPreference = 'Continue'   # 之後都看結束碼
$bin = 'C:\Windows\System32\OpenSSH'
cmd /c "$bin\ssh.exe -V"

$pw = ConvertTo-SecureString ('Aa1!' + [guid]::NewGuid()) -AsPlainText -Force
New-LocalUser claude-train -Password $pw | Out-Null; Add-LocalGroupMember -SID S-1-5-32-544 -Member claude-train
New-LocalUser someone -Password $pw | Out-Null; Add-LocalGroupMember -SID S-1-5-32-545 -Member someone -ErrorAction SilentlyContinue

foreach ($k in 'ca', 'ca2', 'long', 'tmp', 'raw') { cmd /c "$bin\ssh-keygen.exe -q -t ed25519 -N `"`" -C $k -f $w\$k" }
foreach ($k in 'ca', 'ca2', 'long', 'tmp', 'raw') { icacls "$w\$k" /inheritance:r /grant:r "$($env:USERNAME):F" | Out-Null }
$ak = 'C:\ProgramData\ssh\administrators_authorized_keys'
Copy-Item "$w\long.pub" $ak; icacls $ak /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null

$opt = "-F none -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=$w\kh -o ConnectTimeout=15"
function Ssh-Try($user, $extra) { $o = cmd /c "$bin\ssh.exe $opt $extra $user@127.0.0.1 whoami 2>&1"; [pscustomobject]@{ Ok = ($LASTEXITCODE -eq 0); Out = "$o" } }
function Sign($ca, $principal, $valid = '-1m:+5m') {
  Remove-Item "$w\tmp-cert.pub" -ErrorAction SilentlyContinue
  cmd /c "$bin\ssh-keygen.exe -q -s $w\$ca -I t -n $principal -V $valid -O clear -O permit-pty $w\tmp.pub"
}
function Cert-Login($user) { Ssh-Try $user "-i $w\tmp -o CertificateFile=$w\tmp-cert.pub" }
function Enroll($argline) { $o = cmd /c "powershell -NoProfile -ExecutionPolicy Bypass -File $script $argline 2>&1"; [pscustomobject]@{ Code = $LASTEXITCODE; Out = ($o -join "`n") } }

$r = Ssh-Try claude-train "-i $w\long"; Ok '接入前：長期鑰匙登得進去' $r.Ok $r.Out
Sign ca claude-train@w680; $r = Cert-Login claude-train; Ok '接入前：證進不去' (-not $r.Ok) $r.Out
$before = [IO.File]::ReadAllBytes($cfg)

# 擋該擋的，而且什麼都不改
$r = Enroll "install -Name w680 -Account claude-train -Ca $w\ca"; Ok '拿私鑰當章：拒絕' ($r.Code -ne 0 -and $r.Out -notmatch 'BEGIN') $r.Out
$r = Enroll "install -Name w680 -Account administrator -Ca $w\ca.pub"; Ok 'administrator：拒絕' ($r.Code -ne 0) $r.Out
$r = Enroll "install -Name w680 -Account nobody-here -Ca $w\ca.pub"; Ok '不存在的帳號：拒絕' ($r.Code -ne 0) $r.Out
Add-Content $cfg "`r`nTrustedUserCAKeys C:/x.pub" -Encoding ascii
$r = Enroll "install -Name w680 -Account claude-train -Ca $w\ca.pub"; Ok '已有別的章：拒絕' ($r.Code -ne 0) $r.Out
[IO.File]::WriteAllBytes($cfg, $before)
Ok '被拒之後沒留下章' (-not (Test-Path 'C:\ProgramData\ssh\roundtable_ca.pub'))

# 開一條長連線，看接入（要重啟 sshd）時會不會斷
$held = Start-Process "$bin\ssh.exe" -ArgumentList "$opt -i $w\long claude-train@127.0.0.1 ping -n 90 127.0.0.1" -PassThru -WindowStyle Hidden -RedirectStandardOutput "$w\held.txt"
Start-Sleep 5

# 真的透過 SSH 進去接入，跟 W680 上會做的一樣
Copy-Item $script "$w\enroll.ps1"; icacls $w /grant '*S-1-5-32-544:(OI)(CI)RX' | Out-Null
$o = cmd /c "$bin\ssh.exe $opt -i $w\long claude-train@127.0.0.1 powershell -NoProfile -ExecutionPolicy Bypass -File $w\enroll.ps1 install -Name w680 -Account claude-train -Ca $w\ca.pub 2>&1"
Ok '透過 SSH 接入成功' ($LASTEXITCODE -eq 0) ($o -join "`n")
Write-Host "NOTE 接入途中既有的長連線還活著：$(-not $held.HasExited)"
Ok 'sshd 在跑' ((Get-Service sshd).Status -eq 'Running')
Ok '一次性排程有清掉' (-not (Get-ScheduledTask roundtable-sshd-restart -ErrorAction SilentlyContinue))

Sign ca claude-train@w680; $r = Cert-Login claude-train; Ok '對的證：登得進去' ($r.Ok -and $r.Out -match 'claude-train') $r.Out
$r = Cert-Login someone; Ok '同一張證登別的帳號：被擋' (-not $r.Ok) $r.Out
Sign ca claude-train@other; $r = Cert-Login claude-train; Ok '別台的證：被擋' (-not $r.Ok) $r.Out
Sign ca claude-train; $r = Cert-Login claude-train; Ok '主體只寫帳號：被擋' (-not $r.Ok) $r.Out
Sign ca claude-train@w680 '-10m:-5m'; $r = Cert-Login claude-train; Ok '過期的證：被擋' (-not $r.Ok) $r.Out
Sign ca2 claude-train@w680; $r = Cert-Login claude-train; Ok '別顆章的證：被擋' (-not $r.Ok) $r.Out
$r = Ssh-Try claude-train "-i $w\raw"; Ok '沒簽過的鑰匙：被擋' (-not $r.Ok) $r.Out
$r = Ssh-Try claude-train "-i $w\long"; Ok '原本的長期鑰匙：照舊能用' $r.Ok $r.Out

$h = (Get-FileHash $cfg).Hash
$r = Enroll "install -Name w680 -Account claude-train -Ca $w\ca.pub"; Ok '重跑一次：不改也不重啟' ($r.Code -eq 0 -and (Get-FileHash $cfg).Hash -eq $h -and $r.Out -notmatch 'bak-roundtable') $r.Out
$r = Enroll "install -Name other -Account claude-train -Ca $w\ca.pub"; $c = Get-Content C:\ProgramData\ssh\principals\claude-train
Write-Host "NOTE 換名字重跑：code=$($r.Code) principals=$($c -join '|')"
$r = Enroll "install -Name w680 -Account claude-train -Ca $w\ca.pub"

# 接在別顆章上時，install 不會偷偷多認一顆
$r = Enroll "install -Name w680 -Account claude-train -Ca $w\ca2.pub"; Ok '已接入、換一顆章 install：拒絕' ($r.Code -ne 0) $r.Out
# 上次重啟沒確認：重跑要真的再重啟
Set-Content C:\ProgramData\ssh\roundtable-restart-pending x
$p1 = (Get-CimInstance Win32_Service -Filter "Name='sshd'").ProcessId
$r = Enroll "install -Name w680 -Account claude-train -Ca $w\ca.pub"; $p2 = (Get-CimInstance Win32_Service -Filter "Name='sshd'").ProcessId
Ok '上次沒重啟成功：重跑會補重啟' ($r.Code -eq 0 -and $p1 -ne $p2 -and -not (Test-Path C:\ProgramData\ssh\roundtable-restart-pending)) $r.Out

# 換章
$r = Enroll "add-ca -Ca $w\ca2.pub"; Ok 'add-ca' ($r.Code -eq 0) $r.Out
Sign ca2 claude-train@w680; $r = Cert-Login claude-train; Ok '新章的證：登得進去' $r.Ok $r.Out
$fp = ((cmd /c "$bin\ssh-keygen.exe -lf $w\ca.pub") -split ' ')[1]
$r = Enroll "drop-ca -Fingerprint $fp"; Ok 'drop-ca' ($r.Code -eq 0) $r.Out
Sign ca claude-train@w680; $r = Cert-Login claude-train; Ok '舊章的證：被擋' (-not $r.Ok) $r.Out
$fp2 = ((cmd /c "$bin\ssh-keygen.exe -lf $w\ca2.pub") -split ' ')[1]
$r = Enroll "drop-ca -Fingerprint $fp2"; Ok '最後一顆章：不給拿' ($r.Code -ne 0) $r.Out
$r = Enroll 'check'; Write-Host $r.Out; Ok 'check 看得到章與帳號' ($r.Code -eq 0 -and $r.Out.Contains($fp2) -and $r.Out -match 'account_as=claude-train principals=claude-train@w680') $r.Out

# 退回
$r = Enroll 'rollback'; Ok 'rollback' ($r.Code -eq 0) $r.Out
Ok 'sshd_config 跟接入前一字不差' ([Convert]::ToBase64String([IO.File]::ReadAllBytes($cfg)) -ceq [Convert]::ToBase64String($before))
Sign ca2 claude-train@w680; $r = Cert-Login claude-train; Ok '退回後：證進不去' (-not $r.Ok) $r.Out
$r = Ssh-Try claude-train "-i $w\long"; Ok '退回後：長期鑰匙照舊能用' $r.Ok $r.Out

# 新設定檢查得過、sshd 卻起不來（綁一個這台沒有的位址）：要自動放回舊設定，門還開著。順便放一顆殘留的舊章
Copy-Item "$w\ca2.pub" C:\ProgramData\ssh\roundtable_ca.pub
$t = [IO.File]::ReadAllText($script).Replace('$block = @($Begin,', '$block = @($Begin, "ListenAddress 203.0.113.9",')
[IO.File]::WriteAllText("$w\broken.ps1", $t, (New-Object Text.UTF8Encoding($true)))
$o = cmd /c "powershell -NoProfile -ExecutionPolicy Bypass -File $w\broken.ps1 install -Name w680 -Account claude-train -Ca $w\ca.pub 2>&1"
Ok 'sshd 起不來：回報 ROLLED_BACK' ($LASTEXITCODE -ne 0 -and "$o" -match 'ROLLED_BACK') "$o"
Ok 'sshd 起不來：設定已放回' ([Convert]::ToBase64String([IO.File]::ReadAllBytes($cfg)) -ceq [Convert]::ToBase64String($before))
$r = Ssh-Try claude-train "-i $w\long"; Ok 'sshd 起不來之後：門還開著' $r.Ok $r.Out
$r = Enroll "install -Name w680 -Account claude-train -Ca $w\ca.pub"; Ok '修好再接：成功' ($r.Code -eq 0) $r.Out
Sign ca2 claude-train@w680; $r = Cert-Login claude-train; Ok '殘留的舊章沒有復活' (-not $r.Ok) $r.Out
Sign ca claude-train@w680; $r = Cert-Login claude-train; Ok '這次給的章能用' $r.Ok $r.Out

if ($fails) { Write-Host "$fails 項沒過"; exit 1 }
Write-Host '全部通過'; exit 0
