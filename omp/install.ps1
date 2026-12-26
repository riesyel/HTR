# Install for the current project, or pass the extensions directory of an OMP profile.
param([string]$ExtensionsDir = (Join-Path $PWD '.omp/extensions'), [switch]$Fixed)
$ErrorActionPreference = 'Stop'
$target = Join-Path $ExtensionsDir 'htr'
if ((Test-Path -LiteralPath $target) -and !(Test-Path -LiteralPath "$target/classification.json")) {
    throw "Refusing to overwrite an unrelated extension at $target"
}
New-Item -ItemType Directory -Force -Path $target | Out-Null
Copy-Item -LiteralPath "$PSScriptRoot/classification.json" -Destination $target
if (!(Test-Path -LiteralPath "$target/overrides.json")) {
    Copy-Item -LiteralPath "$PSScriptRoot/overrides.json" -Destination $target
}
if ($Fixed) {
    foreach ($file in 'universal.mjs', 'routing.mjs') {
        Copy-Item -LiteralPath "$PSScriptRoot/$file" -Destination $target
    }
    Copy-Item -LiteralPath "$PSScriptRoot/fixed.mjs" -Destination "$target/index.js"
} else {
    Copy-Item -LiteralPath "$PSScriptRoot/universal.mjs" -Destination "$target/index.js"
}
Write-Output "Installed HTR in $target. Start a new omp session."
