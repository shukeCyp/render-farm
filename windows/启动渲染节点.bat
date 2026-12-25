@echo off
setlocal
chcp 65001 >nul
set PYTHONUTF8=1

if exist "%~dp0render-node.exe" (
    "%~dp0render-node.exe" %*
    goto :done
)

cd /d "%~dp0.."

where uv >nul 2>nul
if %errorlevel%==0 (
    uv run --no-project --with httpx python windows\run_worker.py %*
    goto :done
)

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 windows\run_worker.py %*
    goto :done
)

where python >nul 2>nul
if %errorlevel%==0 (
    python windows\run_worker.py %*
    goto :done
)

echo [Error] 未找到 Python 或 uv，请先安装 Python 3.10+ 或 uv。
echo 下载地址: https://www.python.org/downloads/ 或 https://docs.astral.sh/uv/

:done
if errorlevel 1 pause
