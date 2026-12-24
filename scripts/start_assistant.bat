@echo off
chcp 65001 >nul
cd /d "%~dp0\.."
where python >nul 2>&1
if %errorlevel%==0 (
  python assistant\cli.py ui --mode auto
) else (
  py -3 assistant\cli.py ui --mode auto
)
pause
