$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

Write-Host "Starting YouTubeAgency (Phase 1 - Foundation)..." -ForegroundColor Cyan
python main.py @args
