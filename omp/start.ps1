# Opt in for this OMP process only; keep the caller's working directory and model.
$previous = $env:HTR_ADAPTER
try {
    $env:HTR_ADAPTER = 'legacy'
    & omp --config "$PSScriptRoot/session.yml" -e "$PSScriptRoot/index.mjs" @args
} finally { $env:HTR_ADAPTER = $previous }
exit $LASTEXITCODE
