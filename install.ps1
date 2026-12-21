# FreeTalon front door — Windows.
#
#   Win+R, then:
#   powershell -c "irm https://raw.githubusercontent.com/inertiald/FreeTalon/main/install.ps1 | iex"
#
# Thin by design (docs/install-pathway-design.md §2): check the
# environment, then take the WSL2 door — the Linux front door runs
# inside WSL2's Ubuntu, and WSL2 localhost forwarding makes the
# dashboard answer in the Windows browser. If WSL2 is missing, this
# script prints the exact enable commands and stops: it never
# silently elevates, reboots, or reconfigures the machine.
#
# NOTE: written to the same rules as install.sh but not yet proven
# on a real Windows machine (the lab has none) — see the design
# doc's honest-limits note.

$ErrorActionPreference = 'Stop'

function Say($msg) { Write-Host "freetalon-install: $msg" }
function Die($msg) { Write-Host "freetalon-install: ERROR: $msg" -ForegroundColor Red; exit 1 }

# --- environment checks ---------------------------------------------------

if (-not [Environment]::Is64BitOperatingSystem) {
    Die "FreeTalon needs a 64-bit Windows."
}
$build = [Environment]::OSVersion.Version.Build
if ($build -lt 19041) {
    Die "WSL2 needs Windows 10 build 19041+ or Windows 11 (found build $build)."
}
$freeGb = [math]::Floor((Get-PSDrive -Name $env:SystemDrive.Substring(0,1)).Free / 1GB)
if ($freeGb -lt 10) {
    Die "need at least 10 GB free on $($env:SystemDrive) (found ~$freeGb GB)."
}

# --- WSL2 door ---------------------------------------------------------------

$distros = @()
try {
    $distros = (wsl.exe --list --quiet) -replace "`0", "" |
        Where-Object { $_.Trim() -ne "" } | ForEach-Object { $_.Trim() }
} catch {
    $distros = @()
}

$ubuntu = $distros | Where-Object { $_ -like "Ubuntu*" } | Select-Object -First 1

if (-not $ubuntu) {
    Say "WSL2 with Ubuntu is the Windows front door, and it is not set up yet."
    Say ""
    Say "Run these in an ELEVATED PowerShell, then reboot, open Ubuntu once"
    Say "to finish its first-run setup, and re-run this installer:"
    Say ""
    Say "    wsl --install -d Ubuntu"
    Say ""
    Say "Nothing was changed on this machine."
    exit 0
}

Say "installing inside WSL2 distro '$ubuntu' (the Linux front door runs there)"
wsl.exe -d $ubuntu -- bash -lc "curl -fsSL https://raw.githubusercontent.com/inertiald/FreeTalon/main/install.sh | sh"
if ($LASTEXITCODE -ne 0) {
    Die "the Linux installer inside WSL2 exited with $LASTEXITCODE."
}

Say ""
Say "Dashboard: http://127.0.0.1:7860 (WSL2 forwards it to this browser)"
Say "For FreeTalon as this machine's OS instead, see the media flow in"
Say "docs/install-pathway-design.md (section 3) — whole disk or a partition."
