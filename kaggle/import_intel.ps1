# Import Kaggle Qwythos Output into konnekt.db & ledgers
param(
    [string]$Path = "",
    [string]$Kernel = ""
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

if ($Kernel) {
    .\.venv\Scripts\konnekt.exe kaggle-import --kernel $Kernel
} elseif ($Path) {
    .\.venv\Scripts\konnekt.exe kaggle-import --path $Path
} else {
    .\.venv\Scripts\konnekt.exe kaggle-import
}
