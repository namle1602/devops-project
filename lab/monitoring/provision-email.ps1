param([string]$Runtime = 'D:/Codex-Workspace/uc02-runtime')

$ErrorActionPreference = 'Stop'
$Runtime = (Resolve-Path -LiteralPath $Runtime).Path
$secretDir = Join-Path $Runtime 'smtp'
if (!(Test-Path -LiteralPath $secretDir)) {
    New-Item -ItemType Directory -Path $secretDir | Out-Null
}
$permissions = New-Object System.Security.AccessControl.DirectorySecurity
$permissions.SetAccessRuleProtection($true, $false)
$sids = @([System.Security.Principal.WindowsIdentity]::GetCurrent().User,
    (New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')))
foreach ($sid in $sids) {
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
        $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    $permissions.AddAccessRule($rule)
}
Set-Acl -LiteralPath $secretDir -AclObject $permissions

function Use-AppPassword([string]$Label,[scriptblock]$Use) {
    $entry = Read-Host "Nhap App Password $Label" -AsSecureString
    $buffer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($entry)
    try {
        $value = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($buffer) -replace '\s',''
        if ($value -cnotmatch '^[a-zA-Z0-9]{16}$') {
            throw 'Gmail App Password must have 16 characters after removing spaces.'
        }
        & $Use $value
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($buffer)
        $entry.Dispose()
    }
}

$key = (Resolve-Path -LiteralPath "$env:USERPROFILE/.ssh/vm-jenkins_key.pem").Path
$ssh = Get-Command ssh.exe
$remote = 'azureuser@100.112.57.6'
$install = '/usr/local/libexec/uc02-install-smtp-secret'
& $ssh.Source -o BatchMode=yes -o StrictHostKeyChecking=yes -i $key $remote "sudo -n test -x $install"
if ($LASTEXITCODE -ne 0) { throw 'Cannot reach watcher credential installer.' }

Use-AppPassword 'UC02-Alertmanager' {
    param($password)
    $dest = Join-Path $secretDir 'alertmanager-password'
    $scratch = Join-Path $secretDir ([Guid]::NewGuid().ToString('N'))
    try {
        [IO.File]::WriteAllText($scratch, $password, [Text.Encoding]::ASCII)
        if (Test-Path -LiteralPath $dest) { [IO.File]::Replace($scratch,$dest,$null) }
        else { [IO.File]::Move($scratch,$dest) }
    } finally {
        if (Test-Path -LiteralPath $scratch) { Remove-Item -LiteralPath $scratch }
    }
    Write-Output 'Alertmanager credential installed.'
}
Use-AppPassword 'UC02-Independent-Watcher' {
    param($password)
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo.FileName = $ssh.Source
    $proc.StartInfo.Arguments = "-o BatchMode=yes -o StrictHostKeyChecking=yes -i `"$key`" $remote sudo -n $install"
    $proc.StartInfo.UseShellExecute = $false
    $proc.StartInfo.RedirectStandardInput = $true
    try {
        if (!$proc.Start()) { throw 'Cannot start watcher credential transfer.' }
        $proc.StandardInput.NewLine = "`n"
        $proc.StandardInput.WriteLine($password)
        $proc.StandardInput.Close()
        if (!$proc.WaitForExit(20000)) { $proc.Kill(); throw 'Watcher credential transfer timed out.' }
        if ($proc.ExitCode -ne 0) { throw 'Watcher credential installer failed.' }
    } finally { $proc.Dispose() }
}
