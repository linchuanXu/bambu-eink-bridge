@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 bambu_bridge.py %*
) else (
  python bambu_bridge.py %*
)
if errorlevel 1 (
  echo.
  echo 如果提示找不到 python：先安装 Python 3 https://www.python.org/downloads/ ，安装时勾选 Add python.exe to PATH
)
pause
