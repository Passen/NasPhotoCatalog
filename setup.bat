@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PY=backend\.venv\Scripts\python.exe"
set "INSTALL=-e backend[dev]"
if /i "%~1"=="--reader-only" set "INSTALL=-r scripts\reader-requirements.txt"
where uv >nul 2>&1
if errorlevel 1 goto system_python
if not exist "%PY%" uv venv --seed --python 3.11 backend\.venv
if not exist "%PY%" goto failed
uv pip install --python "%PY%" %INSTALL%
if errorlevel 1 goto failed
goto installed

:system_python
if exist "%PY%" goto pip_install
where py >nul 2>&1
if not errorlevel 1 py -3.11 -m venv backend\.venv
if not exist "%PY%" python -m venv backend\.venv
if not exist "%PY%" goto failed
:pip_install
"%PY%" -m pip install %INSTALL%
if errorlevel 1 goto failed

:installed
if /i "%~1"=="--reader-only" goto reader_ready
echo 正在检查核心模型。可选模型请另行安装。
"%PY%" -B -X utf8 scripts\download_models.py
if errorlevel 1 goto models_missing
echo 初始化完成。请运行 start.bat
goto done

:reader_ready
echo 轻量零模型环境初始化完成。可运行 start-reader.bat 进入只读查阅模式，或运行 start.bat 进入零模型可编辑工作站。
goto done

:failed
echo 依赖安装失败。请检查 Python 3.11 x64 和网络连接。
pause
exit /b 1

:models_missing
echo 核心模型未完整安装。请按 README 的离线说明补齐模型。
pause
exit /b 1

:done
pause
exit /b 0
