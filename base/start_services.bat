@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set PY=py -3
where py >nul 2>nul || set PY=python
set LAUNCHER=%~dp0service_launcher.py
set ROOT=%~dp0..
set CONF=%ROOT%\company_conf

rem 用法1：把 services_*.json 或 company_conf 目录拖到本 bat 上
if not "%~1"=="" (
    "%PY%" "%LAUNCHER%" -f "%~1"
    goto :eof
)

rem 用法2：无参双击，列出 company_conf 下所有清单，或选 [A] 全部拉起
echo === 选择要启动的服务清单 ===
set /a N=0
for %%F in ("%CONF%\services_*.json") do (
    set /a N+=1
    set "ITEM!N!=%%F"
    echo   [!N!] %%~nxF
)
if %N%==0 (
    echo 未在 %CONF% 找到 services_*.json
    pause
    goto :eof
)
echo   [A] 全部拉起
echo   [0] 退出
set "SEL="
set /p SEL=请输入编号:
if /i "%SEL%"=="A" (
    "%PY%" "%LAUNCHER%" -f "%CONF%"
    goto :eof
)
if "%SEL%"=="0" goto :eof
if not defined ITEM%SEL% (
    echo 无效编号
    pause
    goto :eof
)
"%PY%" "%LAUNCHER%" -f "!ITEM%SEL%!"
pause
