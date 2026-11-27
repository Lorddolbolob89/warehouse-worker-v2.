@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv-staging\Scripts\python.exe" (
    where py >nul 2>&1
    if errorlevel 1 (
        python -m venv ".venv-staging" || exit /b 1
    ) else (
        py -3 -m venv ".venv-staging" || exit /b 1
    )
)
".venv-staging\Scripts\python.exe" -m pip --isolated install -r requirements.txt || exit /b 1
if not exist ".env.staging" copy /y ".env.staging.example" ".env.staging" >nul || exit /b 1
echo Setup complete. Fill in .env.staging locally.
