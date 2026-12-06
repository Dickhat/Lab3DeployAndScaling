[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('blue', 'green')]
    [string]$ActiveBackend
)

& python (Join-Path $PSScriptRoot 'lab3.py') failover $ActiveBackend
if ($LASTEXITCODE -ne 0) { throw 'Failover verification failed.' }
