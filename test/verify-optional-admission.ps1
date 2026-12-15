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
        if ($kinds -ceq $withPolicy) {
            $manifest = $output -join "`n"
            foreach ($text in 'name: agco.gpu-topology.aks.azure.com', 'policyName: agco.gpu-topology.aks.azure.com',
                     'gpu-topology.aks.azure.com/injection: enabled', "'gpu-topology.aks.azure.com/default-inject': 'true'") {
                if (!$manifest.Contains($text)) { throw "Missing admission setting: $text" }
            }
            if ($manifest.Contains('gpu-topology.example.com')) { throw 'Unexpected legacy admission key' }
        }
        $policy = if ($options -contains 'injection.policy=auto') { 'auto' } else { 'opt-in' }
        $flags = @($output -match '^\s*- --injection-policy=')
        if ($flags.Count -ne 1 -or $flags[0].Trim() -cne "- --injection-policy=$policy") {
            throw "Expected exactly one --injection-policy=$policy argument for $version $options"
        }
    }
    Write-Output "PASS $version $options"
}

$agent = 'DaemonSet'
$withPolicy = 'DaemonSet,MutatingAdmissionPolicy,MutatingAdmissionPolicyBinding'
foreach ($version in '1.35.0', '1.36.4') {
    Assert-Render $version @() $agent
    Assert-Render $version @('--set', 'admission.enabled=false') $agent
    Assert-Render $version @('--set-string', 'admission.enabled=false') $agent
    Assert-Render $version @('--set-string', 'injection.policy=auto') $agent
}
Assert-Render '1.36.4' @('--set-string', 'injection.policy=invalid') '' 'injection.policy must be opt-in or auto'
Assert-Render '1.36.4' @('--set', 'injection.policy=false') '' 'injection.policy must be opt-in or auto'
Assert-Render '1.36.4' @('--set', 'injection.policy=auto', '--set', 'admission.enabled=true') '' 'auto requires admission.enabled=false'
Assert-Render '1.36.4' @('--set', 'admission.enabled=true') $withPolicy
Assert-Render '1.36.4' @('--set-string', 'admission.enabled=true') $withPolicy
Assert-Render '1.35.0' @('--set', 'admission.enabled=true') '' 'native admission requires Kubernetes 1.36'
Assert-Render '1.36.4' @('--set-string', 'admission.enabled=typo') '' 'admission.enabled must be true or false'
