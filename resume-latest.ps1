# Opens VS Code Claude Code panel directly into the most recently
# Telegram-driven session. Bind to a hotkey or run from a desktop shortcut.

$ErrorActionPreference = 'Stop'
$BridgeDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$LatestPath = Join-Path $BridgeDir 'latest-session.txt'

if (-not (Test-Path $LatestPath)) {
  Write-Host "No latest session recorded yet."
  exit 1
}

$session = (Get-Content $LatestPath -Raw).Trim()
if (-not $session) {
  Write-Host "latest-session.txt is empty."
  exit 1
}

$uri = "vscode://anthropic.claude-code/open?session=$session"
Write-Host "Opening session $session"
Start-Process $uri
