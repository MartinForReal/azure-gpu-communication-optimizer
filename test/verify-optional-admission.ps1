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
        $local = $options -contains 'provider.enabled=true'
        $rails = $options -contains 'provider.railInventory=true'
        $dranet = $options -contains 'provider.dranetWebhook=true'
        if (($output -join "`n").Contains('--dranet-webhook-dir=/run/agco/dranet') -ne $dranet -or
            @($output -match 'mountPath: /host-gpus, readOnly: true').Count -ne (1 + [int]$dranet)) {
            throw "Unexpected DRANET webhook settings: $options"
        }
        if ($rails -and (!($output -join "`n").Contains('path: /etc/agco, type: DirectoryOrCreate') -or
                         !($output -join "`n").Contains('mountPath: /etc/agco, readOnly: true'))) {
            throw 'Missing rail inventory must not prevent startup or require sidecar write access'
        }
        if (($output -join "`n").Contains('--topology-provider') -ne $local -or
            ($output -join "`n").Contains('path: /run/agco') -ne $local -or
            ($output -join "`n").Contains('--rail-file=') -ne ($options -contains 'provider.railInventory=true')) {
            throw "Unexpected provider settings: $options"
        }
        $flags = @($output -match '^\s*- --injection-policy=')
        if ($flags.Count -ne 1 -or $flags[0].Trim() -cne "- --injection-policy=$policy") {
            throw "Expected exactly one --injection-policy=$policy argument for $version $options"
        }
    }
    Write-Output "PASS $version $options"
}

$agent = 'DaemonSet'
$withPolicy = 'DaemonSet,MutatingAdmissionPolicy,MutatingAdmissionPolicyBinding'
Assert-Render '1.36.4' @('--set','provider.enabled=true') $agent
Assert-Render '1.36.4' @('--set','provider.enabled=true','--set','provider.dranetWebhook=true') $agent
Assert-Render '1.36.4' @('--set','provider.dranetWebhook=true') '' 'requires provider.enabled'
Assert-Render '1.36.4' @('--set-string','provider.dranetWebhook=true') '' 'provider settings must be boolean'
Assert-Render '1.36.4' @('--set','provider.enabled=true','--set','provider.railInventory=true') $agent
Assert-Render '1.36.4' @('--set','provider.railInventory=true') '' 'requires provider.enabled'
Assert-Render '1.36.4' @('--set-string','provider.enabled=typo') '' 'provider settings must be boolean'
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
