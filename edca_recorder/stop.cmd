@echo off
if exist "%~dp0private\watch.pid" echo stop>"%~dp0private\stop.flag"
