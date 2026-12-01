@echo off
rem Ollama local server - portable install, D drive only
title Ollama serve  [%~dp0ollama]
set OLLAMA_MODELS=%~dp0models
set OLLAMA_HOST=127.0.0.1:11434
set OLLAMA_KEEP_ALIVE=30s
set OLLAMA_FLASH_ATTENTION=1
set OLLAMA_NUM_PARALLEL=1
set OLLAMA_MAX_LOADED_MODELS=3
"%~dp0ollama\ollama.exe" serve
