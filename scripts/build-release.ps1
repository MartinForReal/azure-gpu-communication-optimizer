#Requires -Version 7.3
# Build only: this script does not tag, upload or change any GitHub settings.
param([Parameter(Mandatory)][ValidatePattern('^v[0-9]+\.[0-9]+\.[0-9]+(-[a-z0-9.-]+)?$')][string]$Version)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
Push-Location (Join-Path $PSScriptRoot '..')
$previous = @{}
try {
    if (git status --porcelain --untracked-files=all) { throw 'Build from a clean checkout' }
    $revision = git rev-parse --verify HEAD
    $out = Join-Path $PWD "bin/release/$Version"
    if (Test-Path -LiteralPath $out) { throw "Refusing to overwrite $out" }
    $settings = @{GOOS='linux'; GOARCH='amd64'; GOAMD64='v1'; CGO_ENABLED='0'; GOWORK='off'; GOFLAGS=''}
    foreach ($key in $settings.Keys) {
        $previous[$key] = [Environment]::GetEnvironmentVariable($key)
        [Environment]::SetEnvironmentVariable($key, $settings[$key])
    }
    go mod verify
    $linked = go list -mod=readonly -deps -f '{{if .Module}}{{if not .Module.Main}}{{.Module.Path}}|{{.Module.Version}}|{{.Module.Dir}}{{end}}{{end}}' . |
        Where-Object { $_ } | Sort-Object -Unique
    $notices = [Collections.Generic.List[string]]::new()
    function Add-Notice([string]$name, [string]$file) {
        $notices.Add("----- $name -----`n" + [IO.File]::ReadAllText($file).Replace("`r`n", "`n"))
    }
    Add-Notice 'Azure/azhpc-images topology XML' (Join-Path $PWD 'profiles/LICENSE')
    Add-Notice 'Go' (Join-Path (go env GOROOT) 'LICENSE')
    foreach ($item in $linked) {
        $name, $moduleVersion, $dir = $item -split '\|', 3
        $files = @(Get-ChildItem -LiteralPath $dir -File | Where-Object Name -Match '^(LICENSE|COPYING|NOTICE)(\..*)?$' | Sort-Object Name)
        if (!($files.Name -match '^(LICENSE|COPYING)')) { throw "Review license for $name" }
        foreach ($f in $files) { Add-Notice "$name@$moduleVersion $($f.Name)" $f.FullName }
    }
    New-Item -ItemType Directory -Path $out | Out-Null
    $exe = Join-Path $out 'agco-linux-amd64'
    go build -mod=readonly -trimpath -buildvcs=false -ldflags "-s -w -X main.version=$Version -X main.revision=$revision" -o $exe .
    [IO.File]::WriteAllText((Join-Path $out 'THIRD_PARTY_NOTICES.txt'), ($notices -join "`n`n") + "`n")
    Copy-Item -LiteralPath packaging/agco.service -Destination $out
    Copy-Item -LiteralPath LICENSE -Destination $out
    $meta = [ordered]@{version=$Version; commit=$revision; toolchain=(go env GOVERSION); target='linux/amd64'; cgo=$false}
    [IO.File]::WriteAllText((Join-Path $out 'build.json'), ($meta | ConvertTo-Json -Compress) + "`n")
    $sums = Get-ChildItem -LiteralPath $out -File | Sort-Object Name | ForEach-Object {
        (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant() + '  ' + $_.Name
    }
    [IO.File]::WriteAllText((Join-Path $out 'SHA256SUMS'), ($sums -join "`n") + "`n")
    $sums
} finally {
    foreach ($key in $previous.Keys) { [Environment]::SetEnvironmentVariable($key, $previous[$key]) }
    Pop-Location
}
