$previous = $env:HTR_ADAPTER
try {
    $env:HTR_ADAPTER = 'legacy'
    & omp --config "$PSScriptRoot/gateway.yml" -e "$PSScriptRoot/gateway.mjs" --model htr-muse/muse-v32 @args
} finally { $env:HTR_ADAPTER = $previous }
exit $LASTEXITCODE
