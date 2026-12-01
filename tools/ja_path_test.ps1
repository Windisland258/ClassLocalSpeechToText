param([string]$Wav = "")
# Unzip the release into a folder with a Japanese name and a space (like a Japanese user's PC)
# and run the packaged self-check there, in Japanese mode, with real speech recognition.
$ErrorActionPreference = "Continue"
$name = (-join [char[]](0x65E5,0x672C,0x8A9E)) + " " + (-join [char[]](0x30C6,0x30B9,0x30C8))
$dst = Join-Path $env:TEMP $name
if (Test-Path $dst) { Remove-Item $dst -Recurse -Force }
Write-Output "=== JA-PATH-TEST: extracting to $dst"
Expand-Archive -Path "release\ClassScribe-win64.zip" -DestinationPath $dst -Force
$env:CLASSSCRIBE_NO_OPEN = "1"
$exe = Join-Path $dst "ClassScribe-debug.exe"
$args2 = @("--selfcheck", "--ja")
if ($Wav -and (Test-Path $Wav)) { $args2 += @("--asr", $Wav) }
& $exe @args2
Write-Output "=== JA-PATH-TEST exit code: $LASTEXITCODE"
$rep = Join-Path $dst "selfcheck_report.txt"
if (Test-Path $rep) { Get-Content $rep -Encoding UTF8; Copy-Item $rep "release\selfcheck_japanese_path.txt" -Force }
Remove-Item $dst -Recurse -Force -ErrorAction SilentlyContinue
