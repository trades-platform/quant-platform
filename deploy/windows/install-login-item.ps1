<#
.SYNOPSIS
    Register (or remove) the H1 login item of quant-platform for the current user.

.DESCRIPTION
    Writes only HKCU:\Software\Microsoft\Windows\CurrentVersion\Run\QuantPlatformWeb, whose command is
        "<this dir>\qp.cmd" up --web-only --config "<QpHome>\qp.toml"
    That only makes sure qp-web runs; it never starts qp-exec (doc/00 §4.3). qp-exec is started by hand (`qp up`)
    or from the web console. The script also writes qp-env.cmd next to qp.cmd (QP_HOME, QP_BASE_PY).
    Idempotent; supports -WhatIf / -Confirm. Needs no administrator rights.

.EXAMPLE
    .\install-login-item.ps1 -QpHome D:\qp -BasePython "C:\Program Files\Python312\python.exe"
.EXAMPLE
    .\install-login-item.ps1 -QpHome D:\qp -Uninstall
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$QpHome,
    [string]$BasePython,
    [switch]$Uninstall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$ValueName = 'QuantPlatformWeb'
$QpCmd = Join-Path $PSScriptRoot 'qp.cmd'
$EnvCmd = Join-Path $PSScriptRoot 'qp-env.cmd'

if ($Uninstall) {
    $existing = Get-ItemProperty -Path $RunKey -Name $ValueName -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        if ($PSCmdlet.ShouldProcess("$RunKey\$ValueName", 'Remove login item')) {
            Remove-ItemProperty -Path $RunKey -Name $ValueName
        }
    }
    Write-Output "login item $ValueName removed (qp-web and qp-exec are left running; use qp down to stop)"
    exit 0
}

if (-not $BasePython) { throw '-BasePython is required to install the login item' }
if (-not [System.IO.Path]::IsPathRooted($QpHome)) { throw '-QpHome must be an absolute path' }
if (-not [System.IO.Path]::IsPathRooted($BasePython)) { throw '-BasePython must be an absolute path' }
if (-not (Test-Path -LiteralPath $BasePython -PathType Leaf)) { throw "base python not found: $BasePython" }
$Config = Join-Path $QpHome 'qp.toml'
if (-not (Test-Path -LiteralPath $Config -PathType Leaf)) { throw "qp.toml not found: $Config" }
if (-not (Test-Path -LiteralPath (Join-Path $QpHome 'app\CURRENT') -PathType Leaf)) {
    throw 'no active app version: run tools\build_venvs.py --activate first'
}

$envLines = @(
    '@echo off',
    "set `"QP_HOME=$QpHome`"",
    "set `"QP_BASE_PY=$BasePython`""
)
if ($PSCmdlet.ShouldProcess($EnvCmd, 'Write QP_HOME / QP_BASE_PY')) {
    Set-Content -LiteralPath $EnvCmd -Value $envLines -Encoding ASCII
}

$command = "`"$QpCmd`" up --web-only --config `"$Config`""
if ($PSCmdlet.ShouldProcess("$RunKey\$ValueName", "Set login item to: $command")) {
    if (-not (Test-Path -LiteralPath $RunKey)) { New-Item -Path $RunKey -Force | Out-Null }
    Set-ItemProperty -Path $RunKey -Name $ValueName -Value $command
}
Write-Output "login item ${ValueName}: $command"
