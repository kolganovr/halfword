@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo === Установка Halfword ===
echo.

where py >nul 2>nul || goto :no_python
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" || goto :no_python

set "PY=.venv\Scripts\python.exe"
if exist "%PY%" "%PY%" -c "" >nul 2>nul || rmdir /s /q ".venv" 2>nul
if not exist "%PY%" (
    echo Создаю окружение Python...
    py -3 -m venv .venv || goto :fail
)
echo Ставлю зависимости...
"%PY%" -m pip install --disable-pip-version-check -q -r requirements.txt || goto :fail
rem Формы слов: без них исправление опечаток чаще трогает верные слова. Не встало - программа работает и так.
"%PY%" -m pip install --disable-pip-version-check -q "pymorphy3>=2.0" || echo Модуль форм слов не поставился, продолжаю без него.

echo Проверяю, что программа запустится...
"%PY%" -X utf8 -m halfword check || goto :broken

echo Скачиваю модели подсказок, 33 МБ...
"%PY%" -X utf8 -m halfword models || echo Не страшно: Halfword скачает их сам, когда появится связь. До этого подсказок будет мало.

echo.
choice /c YN /m "Скачать локальную ИИ-модель (около 0.8 ГБ, нужна для подсказок-продолжений)"
if errorlevel 2 goto :shortcut
"%PY%" -X utf8 -m halfword setup || echo Не получилось. Повторить можно позже: трей, "Установить ИИ-модель..."

:shortcut
set "WHERE_IS=ярлык на рабочем столе"
"%PY%" -X utf8 -m halfword shortcut desktop || set "WHERE_IS=запускать файлом run.bat из этой папки"
echo.
choice /c YN /m "Запускать Halfword при входе в Windows"
if errorlevel 2 goto :start
"%PY%" -X utf8 -m halfword shortcut startup

:start
start "" ".venv\Scripts\pythonw.exe" -X utf8 -m halfword run
echo.
echo Готово: Halfword запускается, через несколько секунд появится иконка в трее, у часов.
echo Дальше: %WHERE_IS%.
pause
exit /b 0

:no_python
echo Нужен Python 3.10 или новее. Поставить его можно этой командой:
echo     winget install -e --id Python.Python.3.12
echo или с сайта https://www.python.org/downloads/ (оставьте галочку "py launcher").
echo Потом закройте это окно, откройте новое и запустите install.bat ещё раз.
pause
exit /b 1

:broken
echo.
echo Halfword пока не запустится, что делать - написано выше.
pause
exit /b 1

:fail
echo.
echo Установка не удалась, причина в строках выше.
echo Проверьте интернет и запустите install.bat ещё раз. Не помогло - удалите папку .venv и повторите.
pause
exit /b 1
