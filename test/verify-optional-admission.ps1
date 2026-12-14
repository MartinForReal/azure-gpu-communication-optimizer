#Requires -Version 7.3
# Render locally without kubeconfig, a running cluster, or a published image.
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$chart = Join-Path $PSScriptRoot '../chart'

function Assert-Render([string]$version, [string[]]$options, [string]$expected, [string]$errorText = '') {
    $output = helm template agco $chart --kube-version $version --set image=example.invalid/agent:test @options 2>&1
    $status = $LASTEXITCODE
    if ($errorText) {
        if ($status -eq 0 -or ($output -join "`n") -notmatch $errorText) {
            throw "Expected '$errorText' for $version $options, exit $status"
        }
    } else {
        if ($status -ne 0) { throw ($output -join "`n") }
        $kinds = ($output -match '^kind: ' -replace '^kind: ' | Sort-Object) -join ','
        if ($kinds -cne $expected) { throw "$version $options rendered $kinds; expected $expected" }
    }
    Write-Output "PASS $version $options"
}

$agent = 'DaemonSet'
$withPolicy = 'DaemonSet,MutatingAdmissionPolicy,MutatingAdmissionPolicyBinding'
foreach ($version in '1.35.0', '1.36.4') {
    Assert-Render $version @() $agent
    Assert-Render $version @('--set', 'admission.enabled=false') $agent
    Assert-Render $version @('--set-string', 'admission.enabled=false') $agent
}
Assert-Render '1.36.4' @('--set', 'admission.enabled=true') $withPolicy
Assert-Render '1.36.4' @('--set-string', 'admission.enabled=true') $withPolicy
Assert-Render '1.35.0' @('--set', 'admission.enabled=true') '' 'native admission requires Kubernetes 1.36'
Assert-Render '1.36.4' @('--set-string', 'admission.enabled=typo') '' 'admission.enabled must be true or false'
