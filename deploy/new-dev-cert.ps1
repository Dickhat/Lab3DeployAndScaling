[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [System.Net.IPAddress]$IpAddress,
    [switch]$Force
)

$generator = Join-Path $PSScriptRoot "new-dev-cert.py"
$arguments = @($generator, "--ip", $IpAddress.ToString())
if ($Force) { $arguments += "--force" }
& python @arguments
if ($LASTEXITCODE -ne 0) { throw "Certificate generation failed; install the server requirements first." }
