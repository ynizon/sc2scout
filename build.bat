@echo off
cd /d "%~dp0"
set W=%TEMP%\sc2scout_build
python -m PyInstaller --noconfirm --onefile --windowed --name "SC2 Scout" --icon "%~dp0sc2_scout.ico" --add-data "%~dp0sc2_scout.ico;." --collect-all sc2reader --workpath "%W%" --specpath "%W%" --distpath dist sc2_scout.py
python -m PyInstaller --noconfirm --onefile --console --name "SC2 Scout (debug)" --icon "%~dp0sc2_scout.ico" --add-data "%~dp0sc2_scout.ico;." --collect-all sc2reader --workpath "%W%" --specpath "%W%" --distpath dist sc2_scout.py
if /i not "%~1"=="nopause" pause
