@echo off
rem Publie une nouvelle version (build + commit + push + release GitHub). Voir publish.ps1.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0publish.ps1" %*
pause
