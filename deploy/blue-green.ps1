[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('blue', 'green')]
    [string]$Candidate,
    [string]$Release,
    [switch]$SkipBuild
)

$command = @((Join-Path $PSScriptRoot 'lab3.py'), 'switch', $Candidate)
if ($SkipBuild) {
    $command += '--reuse-image'
} else {
    if (-not $Release) { $Release = if ($Candidate -eq 'green') { '1.1.0' } else { '1.0.0' } }
    $command += @('--release', $Release)
}
& python @command
if ($LASTEXITCODE -ne 0) { throw 'Blue-green deployment failed.' }
