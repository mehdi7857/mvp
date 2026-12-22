# Hyperliquid TESTNET: set up and run every test on Windows.
# Usage: powershell -ExecutionPolicy Bypass -File testnet.ps1 0xACCOUNT_ADDRESS
# The API wallet key is typed hidden, lives only in this process and is never written to disk.
param([Parameter(Mandatory = $true)][string]$Address)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if ($Address -notmatch '^0x[0-9a-fA-F]{40}$') { Write-Host "STOP: the address must be 0x + 40 characters"; exit 2 }

$python = $null
$candidates = @(@("py", "-3.12"), @("py", "-3.11"), @("py", "-3.13"), @("python"), @("python3"))
foreach ($c in $candidates) {
    if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
    $extra = @($c | Select-Object -Skip 1)
    try { & $c[0] @extra -c "import sys; sys.exit(sys.version_info < (3, 9))" 2>$null } catch { continue }
    if ($LASTEXITCODE -eq 0) { $python = $c; break }
}
if (-not $python) { Write-Host "STOP: Python 3.9 or newer is needed: https://www.python.org/downloads/"; exit 2 }

Write-Host "[1/3] Installing packages in a separate folder"
$bin = if ($env:OS -eq "Windows_NT") { ".venv\Scripts\python.exe" } else { ".venv/bin/python" }
if (-not (Test-Path $bin)) {
    $extra = @($python | Select-Object -Skip 1)
    & $python[0] @extra -m venv .venv
    if ($LASTEXITCODE -ne 0) { Write-Host "STOP: could not create the Python environment"; exit 2 }
}
& $bin -m pip install -q --disable-pip-version-check python-dotenv==1.0.1 requests==2.32.3 hyperliquid-python-sdk==0.24.1
if ($LASTEXITCODE -ne 0) { Write-Host "STOP: package installation failed"; exit 2 }

Write-Host "[2/3] Paste the API wallet PRIVATE KEY and press Enter. Only stars are shown."
$secure = Read-Host -AsSecureString "Key"
$key = (New-Object System.Net.NetworkCredential("", $secure)).Password -replace '\s', ''
if ($key -match '^(0x)?[0-9a-fA-F]{40}$') { Write-Host "STOP: that is an address, not a private key."; exit 2 }
if ($key -notmatch '^(0x)?[0-9a-fA-F]{64}$') { Write-Host "STOP: a private key has 64 characters after 0x."; exit 2 }

New-Item -ItemType Directory -Force logs | Out-Null
$log = Join-Path "logs" ("testnet_suite_" + (Get-Date -Format "yyyyMMdd_HHmmss") + ".log")
Write-Host "[3/3] Running all tests with TEST money. This takes several minutes; leave the window open."
$names = "HL_ADDRESS", "HL_PRIVATE_KEY", "HYPERLIQUID_ADDRESS", "HYPERLIQUID_PRIVATE_KEY"
foreach ($n in $names) { Remove-Item "Env:$n" -ErrorAction SilentlyContinue }
$env:HL_TESTNET_ADDRESS = $Address
if (-not $env:VECTOR_TESTNET_DAILY_LOSS_LIMIT) { $env:VECTOR_TESTNET_DAILY_LOSS_LIMIT = "0.01" }
$env:PYTHONUTF8 = "1"
$ErrorActionPreference = "Continue"
try {
    $env:HL_TESTNET_PRIVATE_KEY = $key
    & $bin -u -m testnet_suite 2>&1 | ForEach-Object { "$_" } | Tee-Object -FilePath $log
    $code = $LASTEXITCODE
} finally {
    Remove-Item Env:HL_TESTNET_PRIVATE_KEY -ErrorAction SilentlyContinue
    $key = $null
}
Write-Host "Log (contains no key): $(Join-Path $PSScriptRoot $log)"
exit $code
