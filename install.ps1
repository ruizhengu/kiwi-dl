# Install megapull on Windows:
#
#   irm https://raw.githubusercontent.com/ruizhengu/megapull/main/install.ps1 | iex
#
# A branch or tag instead of main:   $env:MEGAPULL_REF = "v0.3.0"; irm ... | iex
# pipx even though uv is installed:  $env:MEGAPULL_INSTALLER = "pipx"; irm ... | iex
# A local checkout (what CI does):   $env:MEGAPULL_SOURCE = "C:\path\to\megapull"; .\install.ps1
#
# megapull is installed as an isolated tool with uv, or pipx if uv is missing,
# so it never touches your system Python. Update with `megapull update`, remove
# with `megapull remove`.

param(
    [string]$Ref = ""
)

$ErrorActionPreference = "Stop"

$Repo = "https://github.com/ruizhengu/megapull"
if (-not $Ref) { $Ref = if ($env:MEGAPULL_REF) { $env:MEGAPULL_REF } else { "main" } }
$Source = if ($env:MEGAPULL_SOURCE) { $env:MEGAPULL_SOURCE } else { "git+$Repo@$Ref" }
$Installer = $env:MEGAPULL_INSTALLER

function Ok([string]$Message) { Write-Host "OK  $Message" -ForegroundColor Green }
function Step([string]$Message) { Write-Host ">>  $Message" -ForegroundColor Cyan }
function Note([string]$Message) { Write-Host "    $Message" -ForegroundColor DarkGray }

function Fail([string]$Message) {
    Write-Host "XX  $Message" -ForegroundColor Red
    exit 1
}

Write-Host "megapull installer"
Note ("Windows {0} - {1}" -f [Environment]::OSVersion.Version.ToString(3), $env:PROCESSOR_ARCHITECTURE)
if (-not $env:MEGAPULL_SOURCE) {
    if ($Ref -eq "main") {
        Note "Installing the latest main; set MEGAPULL_REF=v0.3.0 to pin a release."
    } else {
        Note "Installing $Ref."
    }
}
Write-Host ""

if ($Installer -and $Installer -notin @("uv", "pipx")) {
    Fail "MEGAPULL_INSTALLER must be uv or pipx, not '$Installer'."
}
if ($Installer -and -not (Get-Command $Installer -ErrorAction SilentlyContinue)) {
    Fail "MEGAPULL_INSTALLER=$Installer, but $Installer is not on your PATH."
}

if ($Installer -ne "pipx" -and (Get-Command uv -ErrorAction SilentlyContinue)) {
    Step "Installing with uv from $Source"
    uv tool install --force --reinstall $Source
    $Hint = "uv tool update-shell"
} elseif (Get-Command pipx -ErrorAction SilentlyContinue) {
    Step "Installing with pipx from $Source"
    pipx install --force $Source
    $Hint = "pipx ensurepath"
} else {
    Write-Host "XX  megapull installs with uv (or pipx), and neither is on your PATH." -ForegroundColor Red
    Write-Host "    Install uv, then run this again:"
    Write-Host "      winget install astral-sh.uv                     # Windows"
    Write-Host "      irm https://astral.sh/uv/install.ps1 | iex      # Windows"
    exit 1
}

Write-Host ""
# A fresh install is not on PATH in this session yet, so the shim folder is
# checked directly before falling back to the PATH hint.
$ShimDir = Join-Path $env:USERPROFILE ".local\bin"
$OnPath = Get-Command megapull -ErrorAction SilentlyContinue
if ($OnPath) {
    Ok "Installed $(megapull --version)"
} elseif (Test-Path (Join-Path $ShimDir "megapull.exe")) {
    Ok "Installed"
    Note "The shim folder is not on your PATH in this session: it will be in a new one."
    Note "  $ShimDir"
} else {
    Ok "Installed"
    Note "The install folder is not on your PATH yet: run ``$Hint``, then open a new terminal."
}
Note "Run megapull for the menu, or mpull <link> to download straight away."
