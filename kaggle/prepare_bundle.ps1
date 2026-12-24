# Prepare Kaggle Qwythos Corpus Bundle (safe read-only export)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

.\.venv\Scripts\konnekt.exe kaggle-export
Write-Host ""
Write-Host "Next: Upload data\output\kaggle_qwythos_bundle\qwythos_corpus_bundle.zip as a Private Kaggle Dataset," -ForegroundColor Cyan
Write-Host "attach it to kaggle\qwythos_kaggle_worker.ipynb (GPU T4 x2 + Internet ON), and click 'Save & Run All'." -ForegroundColor Cyan
