@echo off
rem ????????????8765?? Ollama?11434?
powershell -NoProfile -Command ^
  "Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }; Write-Host 'ui stopped'"
powershell -NoProfile -Command ^
  "Get-Process ollama -ErrorAction SilentlyContinue | Stop-Process -Force; Write-Host 'ollama stopped'"
timeout /t 2 >nul