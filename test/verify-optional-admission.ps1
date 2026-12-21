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
        $ucx = @($output -match '^\s*- --allow-ucx\b')
        if ($options -contains 'allowUCX=true') {
            if ($ucx.Count -ne 1 -or $ucx[0].Trim() -cne '- --allow-ucx' -or
                @($output -match '^\s*- --inference=true$').Count -ne 1) {
                throw "Expected both --inference=true and --allow-ucx exactly once for $version $options"
            }
        } elseif ($ucx.Count -ne 0) {
            throw "Unexpected --allow-ucx argument for $version $options"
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

# Direct UCX is an independent inference opt-in; disabled must work with older agents.
Assert-Render '1.36.4' @('--set', 'inference=true') $agent
Assert-Render '1.36.4' @('--set', 'inference=true', '--set', 'allowUCX=false') $agent
Assert-Render '1.36.4' @('--set', 'inference=true', '--set', 'allowUCX=true') $agent
Assert-Render '1.36.4' @('--set', 'allowUCX=true') '' 'allowUCX requires inference=true'
Assert-Render '1.36.4' @('--set', 'inference=true', '--set-string', 'allowUCX=false') '' 'allowUCX must be boolean'
Assert-Render '1.36.4' @('--set', 'inference=true', '--set', 'allowUCX=1') '' 'allowUCX must be boolean'
Assert-Render '1.36.4' @('--set', 'inference=true', '--set', 'allowUCX=null') '' 'allowUCX must be boolean'
# Removing a default during render models the missing key in --reuse-values
# from a release that predates process-wide UCX selection. It must stay off.
Assert-Render '1.36.4' @('--is-upgrade', '--set', 'inference=true', '--set', 'allowUCX=null') $agent
Assert-Render '1.36.4' @('--is-upgrade', '--set', 'inference=true', '--set-string', 'allowUCX=false') '' 'allowUCX must be boolean'

# Discovery and reporting must not grant API access, add a second agent or mount
# writable host paths when not explicitly enabled.
Assert-Render '1.36.4' @('--set', 'nfd.enabled=true', '--set', 'nfd.railInventory=true', '--set', 'ibMetrics=true') $agent
Assert-Render '1.36.4' @('--set', 'nfd.railInventory=true') '' 'railInventory requires nfd.enabled'
Assert-Render '1.36.4' @('--set-string', 'nfd.enabled=false') '' 'must be boolean'
$base = helm template agco $chart --set image=example.invalid/agent:test | Out-String
$enabled = helm template agco $chart --set image=example.invalid/agent:test --set 'nfd.enabled=true,nfd.railInventory=true,ibMetrics=true' | Out-String
foreach ($expected in '--nfd-dir=/host-features','--rail-inventory=/host-rails/inventory.json','--ib-metrics',
          '/etc/kubernetes/node-feature-discovery/features.d','mountPath: /host-rails, readOnly: true') {
    if ($base.Contains($expected) -or !$enabled.Contains($expected)) { throw "Expected opt-in only: $expected" }
}
if (!$enabled.Contains('automountServiceAccountToken: false') -or !$enabled.Contains('node.kubernetes.io/instance-type')) {
    throw 'Missing agent safeguards'
}
