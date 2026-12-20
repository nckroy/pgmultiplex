@echo off
rem Edit this path, then put a shortcut to this file in shell:startup
cd /d C:\pgmultiplex
py -3 pgmultiplex.py -c pgmultiplex.toml --log-file pgmultiplex.log
