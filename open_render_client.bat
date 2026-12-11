@echo off
REM Открывает отдельный изолированный клиент osu!lazer для настройки скина, затемнения, громкости и т.д.
REM Основной клиент osu!lazer и его настройки не затрагиваются.
start "" "%~dp0..\osu\osu.Desktop\bin\Release\net10.0\osu!.exe" --render-client --profile-name=osu-bot-render --auto-audio-device="CABLE Input (VB-Audio Virtual Cable)"
