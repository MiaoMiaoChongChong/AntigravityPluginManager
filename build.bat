@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo [1/2] Checking Python and PyInstaller...
python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] PyInstaller not found. Run: python -m pip install -r requirements.txt
    exit /b 1
)

echo [2/2] Building standalone AntigravityPluginManager.exe...
python -m PyInstaller --noconfirm --clean AntigravityPluginManager.spec
if errorlevel 1 (
    echo [ERROR] Build failed.
    exit /b 1
)

echo.
echo [OK] Build complete: "%~dp0dist\AntigravityPluginManager.exe"
exit /b 0
