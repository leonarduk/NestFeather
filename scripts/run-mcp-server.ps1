# Start nestfeather-advanced's MCP server (the tools behind the chat drawer) in the
# foreground, for when you want it in its own terminal rather than started in
# the background by run-backend.ps1 (which then finds the port in use and
# leaves it alone). Ctrl+C stops it.
#
# Usage: .\scripts\run-mcp-server.ps1 [-Port 8001] [-Restart]
#   -Port defaults to $env:MCP_SERVER_PORT, else 8001. Needs an nestfeather-advanced
#   checkout at $env:NESTFEATHER_ADVANCED_DIR, else the sibling ..\nestfeather-advanced.
#   Point the backend at it with MCP_SERVER_URL=http://localhost:<port>/mcp.
#   -Restart first stops the MCP server already on the port (only that server;
#   anything else holding the port is left alone). Run it from a new terminal
#   to pick up environment variables set since the old server started.
Param(
  # A string, so a bad value gets the usage message below rather than a
  # parameter-binding error. Its default is resolved after the env files load.
  [string]$Port,
  [switch]$Restart
)

$ErrorActionPreference = 'Stop'

$SCRIPT_DIR = Split-Path -Parent $MyInvocation.MyCommand.Path
$REPO_ROOT = Split-Path -Parent $SCRIPT_DIR
Set-Location $REPO_ROOT
. (Join-Path $SCRIPT_DIR 'lib\local-dev.ps1')

# The server imports `backend`, which reads the same env as the backend.
Import-NestFeatherEnv $REPO_ROOT

if (-not $Port) { $Port = if ($env:MCP_SERVER_PORT) { $env:MCP_SERVER_PORT } else { '8001' } }
if (-not (Test-ValidPort $Port)) {
  Write-Host "Invalid port '$Port' (from -Port or MCP_SERVER_PORT; expected 1-65535)." -ForegroundColor Red
  Write-Host 'Usage: .\scripts\run-mcp-server.ps1 [-Port 8001] [-Restart]' -ForegroundColor Red
  exit 2
}
$portNumber = [int]$Port

$proDir = Get-NestFeatherAdvancedDir $REPO_ROOT
if (-not $proDir) {
  Write-Host "nestfeather-advanced not found at $(Get-NestFeatherAdvancedCandidate $REPO_ROOT); clone it there or set NESTFEATHER_ADVANCED_DIR." -ForegroundColor Red
  exit 1
}

# Prefer the repo's virtualenv (created by run-backend.ps1), else python / py.
$venvPython = Join-Path $REPO_ROOT '.venv\Scripts\python.exe'
$python = if (Test-Path $venvPython) { $venvPython }
          elseif (Get-Command python -ErrorAction SilentlyContinue) { 'python' }
          elseif (Get-Command py -ErrorAction SilentlyContinue) { 'py' }
          else { Write-Host 'Python not found; install it from https://www.python.org/downloads/' -ForegroundColor Red; exit 1 }

if ($Restart -and -not (Test-PortFree $portNumber)) {
  # Stops only the nestfeather-advanced MCP server and waits for the port to free.
  & $python -m backend.utils.mcp_server_process stop --port $portNumber
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if (-not (Test-PortFree $portNumber)) {
  Clear-OrphanedMcpWorker $python $portNumber
}

if (-not (Test-PortFree $portNumber)) {
  Write-Host "Port $portNumber is already in use (an MCP server may already be running); pass -Restart to replace it, or another -Port." -ForegroundColor Red
  exit 1
}

$env:PYTHONPATH = Get-McpServerPythonPath $REPO_ROOT $proDir
Write-Host "Starting the MCP server at http://localhost:$portNumber/mcp (nestfeather-advanced: $proDir)" -ForegroundColor Green
& $python @(Get-McpServerArguments $portNumber $REPO_ROOT $proDir)
exit $LASTEXITCODE
