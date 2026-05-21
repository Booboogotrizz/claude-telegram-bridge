# Claude Code Telegram Bridge — hook handler.
# Invoked by Claude Code on Stop, Notification, and UserPromptSubmit events.
# Reads hook JSON from stdin, writes/deletes a pending notification record.
#
# Usage (in settings.json hooks config):
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File <this>.ps1 -Event Stop
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File <this>.ps1 -Event Notification
#   powershell.exe -NoProfile -ExecutionPolicy Bypass -File <this>.ps1 -Event UserPromptSubmit

[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)]
  [ValidateSet('Stop', 'Notification', 'UserPromptSubmit')]
  [string]$Event
)

$ErrorActionPreference = 'Stop'
$BridgeDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Definition)
$PendingDir = Join-Path $BridgeDir 'pending'
$LogPath = Join-Path $BridgeDir 'hooks.log'

function Write-Log([string]$msg) {
  $line = "{0} [{1}] {2}" -f (Get-Date -Format 'yyyy-MM-ddTHH:mm:ss'), $Event, $msg
  Add-Content -Path $LogPath -Value $line -Encoding utf8
}

try {
  $raw = [Console]::In.ReadToEnd()
  if (-not $raw) { Write-Log "no stdin payload"; exit 0 }
  $payload = $raw | ConvertFrom-Json
} catch {
  Write-Log "failed to parse stdin: $_"
  exit 0  # never block Claude on hook errors
}

$sessionId = $payload.session_id
if (-not $sessionId) { Write-Log "no session_id in payload"; exit 0 }

$cwd = $payload.cwd
$workspaceLabel = if ($cwd) { Split-Path $cwd -Leaf } else { 'claude' }
$pendingPath = Join-Path $PendingDir "$sessionId.json"

# UserPromptSubmit: cancel any pending notification for this session
if ($Event -eq 'UserPromptSubmit') {
  if (Test-Path $pendingPath) {
    Remove-Item -Path $pendingPath -Force -ErrorAction SilentlyContinue
    Write-Log "cancelled pending for session $($sessionId.Substring(0,8))"
  }
  exit 0
}

# Pull last assistant message from transcript for context
$message = ''
$transcript = $payload.transcript_path
if ($transcript -and (Test-Path $transcript)) {
  try {
    $lines = Get-Content -Path $transcript -Encoding utf8 -Tail 50
    for ($i = $lines.Count - 1; $i -ge 0; $i--) {
      try {
        $obj = $lines[$i] | ConvertFrom-Json -ErrorAction Stop
      } catch { continue }
      if ($obj.type -eq 'assistant' -and $obj.message.content) {
        $content = $obj.message.content
        if ($content -is [array]) {
          $textParts = @()
          foreach ($block in $content) {
            if ($block.type -eq 'text' -and $block.text) {
              $textParts += $block.text
            }
          }
          $message = ($textParts -join "`n").Trim()
        } elseif ($content -is [string]) {
          $message = $content.Trim()
        }
        if ($message) { break }
      }
    }
  } catch {
    Write-Log "transcript read failed: $_"
  }
}

if ($Event -eq 'Notification' -and $payload.message) {
  $message = "$($payload.message)`n`n$message".Trim()
}

if (-not $message) { $message = '(no message captured)' }

$record = [ordered]@{
  session_id      = $sessionId
  hook            = $Event.ToLower()
  workspace_label = $workspaceLabel
  project_dir     = $cwd
  transcript_path = $transcript
  timestamp       = Get-Date -Format 'yyyy-MM-ddTHH:mm:ss'
  written_at      = [int64]([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
  message         = $message
}

if (-not (Test-Path $PendingDir)) {
  New-Item -ItemType Directory -Path $PendingDir -Force | Out-Null
}

$json = $record | ConvertTo-Json -Depth 6
[System.IO.File]::WriteAllText($pendingPath, $json, [System.Text.Encoding]::UTF8)
Write-Log "wrote pending for session $($sessionId.Substring(0,8)) ($workspaceLabel)"
exit 0
