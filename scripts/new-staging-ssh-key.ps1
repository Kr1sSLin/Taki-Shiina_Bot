[CmdletBinding()]
param(
    [ValidateRange(1, 168)]
    [int]$Hours = 24,
    [string]$KeyDirectory = (Join-Path $env:USERPROFILE ('.ssh\taki-staging-' + (Get-Date -Format 'yyyyMMdd-HHmmss')))
)

$ErrorActionPreference = 'Stop'
$keygen = (Get-Command ssh-keygen.exe -ErrorAction Stop).Source
$KeyDirectory = [System.IO.Path]::GetFullPath($KeyDirectory)
if (Test-Path -LiteralPath $KeyDirectory) {
    throw "目录已存在，不覆盖旧密钥：$KeyDirectory"
}
$tag = Split-Path $KeyDirectory -Leaf
# 注释同时用作撤销标记，不接受能改变 shell 或 sed 含义的目录名。
if ($tag -notmatch '^[A-Za-z0-9_-]+$') {
    throw '密钥目录名只能包含英文字母、数字、下划线和短横线。'
}

New-Item -ItemType Directory -Path $KeyDirectory | Out-Null
# 临时私钥不设口令，由独立目录的 Windows 权限保护，供本轮自动联调使用。
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$acl = New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetOwner($identity.User)
$acl.SetAccessRuleProtection($true, $false)
$rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
    $identity.User, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'
)
$acl.AddAccessRule($rule)
Set-Acl -LiteralPath $KeyDirectory -AclObject $acl

$keyPath = Join-Path $KeyDirectory 'id_ed25519'
$start = New-Object System.Diagnostics.ProcessStartInfo
$start.FileName = $keygen
$start.Arguments = '-q -t ed25519 -N "" -f "{0}" -C "{1}"' -f $keyPath, $tag
$start.UseShellExecute = $false
$start.CreateNoWindow = $true
$start.RedirectStandardOutput = $true
$start.RedirectStandardError = $true
$process = [System.Diagnostics.Process]::Start($start)
$output = $process.StandardOutput.ReadToEnd()
$errorOutput = $process.StandardError.ReadToEnd()
$process.WaitForExit()
if ($process.ExitCode -ne 0) {
    throw "生成密钥失败：$output$errorOutput"
}
$process.Dispose()

$expires = [DateTime]::UtcNow.AddHours($Hours)
$publicKey = [System.IO.File]::ReadAllText("$keyPath.pub").Trim()
$entry = 'no-agent-forwarding,no-port-forwarding,no-X11-forwarding,expiry-time="{0}" {1}' -f $expires.ToString('yyyyMMddHHmmssZ'), $publicKey
$install = @'
#!/bin/sh
set -eu
umask 077
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
touch "$HOME/.ssh/authorized_keys"
chmod 600 "$HOME/.ssh/authorized_keys"
key_line='__ENTRY__'
if ! grep -Fqx -- "$key_line" "$HOME/.ssh/authorized_keys"; then
    printf '\n%s\n' "$key_line" >> "$HOME/.ssh/authorized_keys"
fi
printf '%s\n' '临时公钥已登记；请保留当前终端，另开连接验证。'
'@
$revoke = @'
#!/bin/sh
set -eu
sed -i '/ __TAG__$/d' "$HOME/.ssh/authorized_keys"
printf '%s\n' '临时公钥已撤销；已有 SSH 会话仍需退出。'
'@
$encoding = New-Object System.Text.UTF8Encoding($false)
$installPath = Join-Path $KeyDirectory 'install-public-key.sh'
$revokePath = Join-Path $KeyDirectory 'revoke-public-key.sh'
[System.IO.File]::WriteAllText($installPath, $install.Replace('__ENTRY__', $entry).Replace("`r`n", "`n") + "`n", $encoding)
[System.IO.File]::WriteAllText($revokePath, $revoke.Replace('__TAG__', $tag).Replace("`r`n", "`n") + "`n", $encoding)

Write-Host "私钥路径（不要上传或粘贴内容）：$keyPath"
Write-Host "到期时间：$($expires.ToLocalTime().ToString('yyyy-MM-dd HH:mm:ss zzz'))"
Write-Host '到期后禁止新登录，不会自动断开已有会话。'
Write-Host "登记脚本：$installPath"
Write-Host "撤销脚本：$revokePath"
Write-Host '用目标 SSH 用户登录服务器，在终端粘贴以下脚本（仅含公钥）：'
Write-Host $install.Replace('__ENTRY__', $entry)
