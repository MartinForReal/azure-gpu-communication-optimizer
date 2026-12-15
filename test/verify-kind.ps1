#Requires -Version 7.3
# Only server-side dry runs, on an explicitly selected, disposable kind cluster.
param([Parameter(Mandatory)][string]$Kubeconfig)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$config = (Resolve-Path -LiteralPath $Kubeconfig).Path
$context = kubectl --kubeconfig $config config current-context
if ($context -notmatch '^kind-agco-') { throw 'Expected a disposable kind-agco-* context' }
$k = @('--kubeconfig', $config, '--context', $context)
$ds = kubectl @k -n agco-system get ds agco-gpu-topology -o json | ConvertFrom-Json
if ($ds.status.desiredNumberScheduled -ne 0 -or $ds.status.currentNumberScheduled -ne 0) {
    throw 'A CPU-only cluster should not schedule an agent'
}
$label = 'gpu-topology.aks.azure.com/default-inject'
$annotation = 'gpu-topology.aks.azure.com/inject'
function Check-Pod([string]$name, [hashtable]$limits, [string]$expected,
                   [string]$namespace='training', [string]$opt='', [string]$existing='') {
    $meta = @{name=$name; namespace=$namespace; annotations=@{}; labels=@{keep='yes'}}
    if ($existing) { $meta.labels[$label]=$existing }
    if ($opt) { $meta.annotations[$annotation]=$opt }
    $containers = @(@{name='sidecar';image='registry.k8s.io/pause:3.10'},
                    @{name='worker';image='registry.k8s.io/pause:3.10';resources=@{limits=$limits}})
    $pod = @{apiVersion='v1';kind='Pod';metadata=$meta;spec=@{containers=$containers}}
    $out = $pod | ConvertTo-Json -Depth 12 -Compress | kubectl @k create -f - --dry-run=server -o json | ConvertFrom-Json
    if ([string]$out.metadata.labels.$label -cne $expected -or
        [string]$out.metadata.annotations.$annotation -cne $opt -or $out.metadata.labels.keep -ne 'yes') {
        throw "Unexpected default or override: $name"
    }
    Write-Output "PASS $name"
}
$gpu = @{'nvidia.com/gpu'='1'}
Check-Pod 'nvidia' $gpu 'true'
Check-Pod 'cpu' @{cpu='500m'} ''
Check-Pod 'amd' @{'amd.com/gpu'='1'} ''
Check-Pod 'zero' @{'nvidia.com/gpu'='0'} ''
Check-Pod 'rdma' @{'rdma/ib'='1'} ''
Check-Pod 'unselected' $gpu '' -namespace default
Check-Pod 'excluded' $gpu '' -namespace agco-system
Check-Pod 'preserve-label' $gpu 'false' -existing 'false'
# The admission hint may coexist with an explicit opt-out; the agent must skip.
Check-Pod 'opt-out' $gpu 'true' -opt 'false'
Check-Pod 'explicit' $gpu '' -namespace default -opt 'true'
