@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM ============================================================================
REM  KONNEKT — Single-Handed End-to-End Local Launcher
REM  Defaults: Ollama local models (3-model intelligence tiering + rotation),
REM            Bangalore India + January start, compact headed browser toggle,
REM            and full live terminal telemetry.
REM
REM  Usage:
REM    run_konnekt.bat                 (full: enrich existing + Bangalore Jan hunt)
REM    run_konnekt.bat existing        (only enrich jobs already in konnekt.db)
REM    run_konnekt.bat all             (sweep all 19 boards + consolidated)
REM    run_konnekt.bat headless        (full run with headless browser)
REM    run_konnekt.bat dry-run         (preview offline without network/LLM/writes)
REM ============================================================================

cd /d "%~dp0"

set "MODE=%~1"
if "%MODE%"=="" set "MODE=full"

set "PROFILE=ai_ml"
set "BROWSER_FLAG=--headed"
set "DRY_FLAG="

if /I "%MODE%"=="headless" (
    set "BROWSER_FLAG=--headless --browser"
    set "MODE=full"
)
if /I "%MODE%"=="dry-run" (
    set "DRY_FLAG=--dry-run"
)

echo ============================================================================
echo  [1/6] Bootstrapping Python environment (.venv)...
echo ============================================================================
if not exist ".venv\Scripts\python.exe" (
    echo [SETUP] .venv not found. Creating Python 3.12 environment...
    py -3.12 -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv with py -3.12
        exit /b 1
    )
    call ".venv\Scripts\activate.bat"
    python -m pip install --upgrade pip
    pip install -e ".[dev,fast,browser]"
) else (
    call ".venv\Scripts\activate.bat"
)

if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo [SETUP] Created .env from .env.example
    )
)

echo.
echo ============================================================================
echo  [2/6] Configuring local Ollama 3-model rotation & CPU protection...
echo ============================================================================
REM Keep only 1 model loaded in RAM/VRAM at a time to prevent CPU/memory thrash
set "OLLAMA_MAX_LOADED_MODELS=1"
set "OLLAMA_NUM_PARALLEL=1"
set "OLLAMA_KEEP_ALIVE=2m"

REM Default all LLM calls to local Ollama + intelligence-tiered model rotation
set "KONNEKT_LLM_LOCAL_BASE_URL=http://127.0.0.1:11434/v1"
set "KONNEKT_LLM_BASE_URL=http://127.0.0.1:11434/v1"
set "KONNEKT_LLM_API_KEY=local-ollama"
set "KONNEKT_LLM_MODEL=qwen3.5:2b"
set "KONNEKT_LLM_FAST_MODEL=qwen3.5:2b"
set "KONNEKT_LLM_REASONING_MODEL=qwen3.5:4b"
set "KONNEKT_LLM_DRAFT_MODEL=hf.co/empero-ai/Qwythos-9B-Claude-Mythos-5-1M-GGUF:Q4_K_M"
set "KONNEKT_LLM_ROTATE=true"
set "KONNEKT_LLM_COOLDOWN_SECONDS=1.5"
set "KONNEKT_LLM_REQUESTS_PER_MINUTE=12"
set "KONNEKT_LLM_DAILY_CAP=500"
set "KONNEKT_LLM_TIMEOUT_SECONDS=120.0"

REM Full live terminal visibility
set "KONNEKT_LIVE_TERMINAL=true"

echo   Fast model      : %KONNEKT_LLM_FAST_MODEL%
echo   Reasoning model : %KONNEKT_LLM_REASONING_MODEL%
echo   Drafting model  : %KONNEKT_LLM_DRAFT_MODEL%
echo   Rotation        : %KONNEKT_LLM_ROTATE% (cooldown=%KONNEKT_LLM_COOLDOWN_SECONDS%s, max_loaded=%OLLAMA_MAX_LOADED_MODELS%)

echo.
echo ============================================================================
echo  [3/6] Checking / starting local Ollama runtime...
echo ============================================================================
if /I not "%MODE%"=="dry-run" (
    powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2; exit 0 } catch { exit 1 }"
    if errorlevel 1 (
        where ollama >nul 2>&1
        if errorlevel 1 (
            echo [WARN] ollama.exe not found on PATH. Will fall back to configured cloud endpoint if local fails.
        ) else (
            echo [OLLAMA] Starting minimized local Ollama server...
            start "Ollama Local Server" /min cmd /c "set OLLAMA_MAX_LOADED_MODELS=1&& set OLLAMA_NUM_PARALLEL=1&& ollama serve"
            for /L %%I in (1,1,10) do (
                powershell -NoProfile -Command "Start-Sleep -Seconds 2; try { $null = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2; exit 0 } catch { exit 1 }"
                if not errorlevel 1 goto :ollama_ready
            )
            echo [WARN] Ollama did not respond within 20s; continuing with fallback chain.
        )
    ) else (
        echo [OLLAMA] Local Ollama server is already running on 127.0.0.1:11434.
    )
)
:ollama_ready

echo.
echo ============================================================================
echo  [4/6] Initializing database & running system doctor...
echo ============================================================================
konnekt init-db
konnekt doctor

if /I "%MODE%"=="dry-run" (
    echo.
    echo ============================================================================
    echo  [DRY-RUN] Previewing consolidated Bangalore Jan-start jobs & pipeline...
    echo ============================================================================
    konnekt import-consolidated --profile %PROFILE% --bangalore --jan-start --dry-run
    konnekt run-all --profile %PROFILE% --bangalore --jan-start --dry-run
    goto :summary
)

echo.
echo ============================================================================
echo  [5/6] Enriching ALREADY-FOUND jobs in konnekt.db (domains, JD, people, emails, drafts)...
echo ============================================================================
konnekt prepare-existing --profile %PROFILE% --max-companies 15 --max-people 5 --max-drafts 10 %BROWSER_FLAG% --live
if errorlevel 1 (
    echo [WARN] prepare-existing finished with partial stage errors; continuing...
)

if /I "%MODE%"=="existing" goto :summary

echo.
echo ============================================================================
echo  [6/6] Running Bangalore + January-Start Discovery & Wide-Web Enrichment...
echo ============================================================================
if /I "%MODE%"=="all" (
    set "BOARDS=--board all"
) else (
    set "BOARDS=--board linkedin --board indeed --board glassdoor --board serp-jobs --board wellfound --board instahyre --board naukri --board cutshort --board hirist --board foundit --board startup.jobs --board yc --board wtj --board unstop --board remotive --board remoteok --board himalayas --board weworkremotely --board hn"
)

konnekt run-all --profile %PROFILE% --include-consolidated %BOARDS% --bangalore --jan-start %BROWSER_FLAG% --live --max-companies 15 --max-people 5 --max-drafts 10

:summary
echo.
echo ============================================================================
echo  Ready-to-Send Outreach Queue & Pipeline Report
echo ============================================================================
konnekt today
konnekt report --since 30
echo.
echo [DONE] Check data\output\review_*.csv and data\output\drafts\ for generated emails.
pause
endlocal
