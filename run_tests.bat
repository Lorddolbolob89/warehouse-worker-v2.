@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv-staging\Scripts\python.exe" (
    echo Run setup_staging.bat first.
    exit /b 1
)
".venv-staging\Scripts\python.exe" -E -m unittest discover -s tests -v
exit /b %errorlevel%
