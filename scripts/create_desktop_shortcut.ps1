param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectDirectory
)

$ErrorActionPreference = "Stop"
$cleanProjectDirectory = $ProjectDirectory.Trim().Trim('"').TrimEnd('\')
$resolvedProject = (
    Resolve-Path -LiteralPath $cleanProjectDirectory -ErrorAction Stop
).Path
$launcher = Join-Path $resolvedProject "run_lenz.bat"
$shortcutLauncher = Join-Path $resolvedProject "scripts\launch_lenz.vbs"
if (-not (Test-Path -LiteralPath $launcher)) {
    throw "LENZ launcher was not found: $launcher"
}
if (-not (Test-Path -LiteralPath $shortcutLauncher)) {
    throw "LENZ shortcut launcher was not found: $shortcutLauncher"
}

$desktop = [Environment]::GetFolderPath("Desktop")
$shortcutPath = Join-Path $desktop "LENZ.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = Join-Path $env:SystemRoot "System32\wscript.exe"
$shortcut.Arguments = "`"$shortcutLauncher`""
$shortcut.WorkingDirectory = $resolvedProject
$shortcut.Description = "LENZ desktop analysis"
$shortcut.Save()

Write-Output "Desktop shortcut created: $shortcutPath"
