[CmdletBinding()]
param(
    [ValidateSet('A1_01','B2_01','C3_01','D4_01','E5_01','F6_01','G7_01','H8_01','I9_01')]
    [string[]]$Session,
    [switch]$Serve,
    [ValidateRange(0,3600)][int]$IdleSeconds = 0
)

$ErrorActionPreference = 'Stop'
if (-not $Session) { $Session = @('A1_01','B2_01','C3_01','D4_01','E5_01','F6_01','G7_01','H8_01','I9_01') }

$python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$router = Join-Path $PSScriptRoot 'gpt_channel.py'
if ($Serve) {
    if ($Session.Count -ne 1) { throw 'Select one channel to serve in this tab.' }
    $name = $Session[0]
    $packages = Join-Path $PSScriptRoot '.gpt-routing\runtime\node_modules\@openai'
    $env:CODEX_MANAGED_PACKAGE_ROOT = Join-Path $packages 'codex'
    $env:CODEX_MANAGED_BY_NPM = '1'
    $env:GPT_CODEX_BIN = (Get-Item -LiteralPath (Join-Path $packages 'codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe')).FullName
    $mapFile = Join-Path $PSScriptRoot '.gpt-routing\desktop-threads.json'
    $env:GPT_DESKTOP_THREAD = $null
    if (Test-Path -LiteralPath $mapFile -PathType Leaf) {
        $routes = Get-Content -Raw -LiteralPath $mapFile | ConvertFrom-Json
        $entry = $routes.PSObject.Properties[$name]
        if ($entry) { $env:GPT_DESKTOP_THREAD = ([guid]$entry.Value).ToString() }
    }
    Set-Location -LiteralPath (Join-Path (Join-Path $PSScriptRoot $name) 'GPT')
    $options = @()
    if ($IdleSeconds) { $options = @('--idle-seconds', $IdleSeconds) }
    & $python -B $router serve $name @options
    exit $LASTEXITCODE
}

$terminal = (Get-Command wt.exe -CommandType Application).Source
$shell = (Get-Command powershell.exe -CommandType Application | Select-Object -First 1).Source
$tabArgs = @()
foreach ($name in ($Session | Select-Object -Unique)) {
    $folder = Join-Path (Join-Path $PSScriptRoot $name) 'GPT'
    if (-not (Test-Path -LiteralPath $folder -PathType Container)) { throw "Missing folder: $folder" }
    $state = (& $python -B $router status $name) | ConvertFrom-Json
    if (!$state) { throw "Cannot read channel status: $name" }
    if ($state.status -in 'ready','starting','busy') {
        Write-Output "$name already open"
        continue
    }
    if ($tabArgs.Count) { $tabArgs += ';' }
    $tabArgs += @('new-tab','--title',"9x9 | $name | GPT",'--suppressApplicationTitle','--startingDirectory',$folder,
        $shell,'-NoLogo','-NoProfile','-File',$PSCommandPath,'-Session',$name,'-Serve')
}
if ($tabArgs.Count) {
    & $terminal -w '9x9-GPT' @tabArgs
    if ($LASTEXITCODE -ne 0) { throw "Windows Terminal returned $LASTEXITCODE." }
}
