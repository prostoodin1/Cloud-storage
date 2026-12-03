param(
    [Parameter(Mandatory)][string]$SdkDirectory,
    [Parameter(Mandatory)][string]$JavaDirectory,
    [Parameter(Mandatory)][string]$TestKeystore,
    [string]$SourceDirectory = $PSScriptRoot,
    [string]$OutputDirectory = (Join-Path $PSScriptRoot 'out')
)
$ErrorActionPreference = 'Stop'
function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "QA build command failed: $Program ($LASTEXITCODE)" }
}
$sdkPath = (Resolve-Path -LiteralPath $SdkDirectory).Path
$javaPath = (Resolve-Path -LiteralPath $JavaDirectory).Path
$keyPath = (Resolve-Path -LiteralPath $TestKeystore).Path
$sourcePath = (Resolve-Path -LiteralPath $SourceDirectory).Path
$env:JAVA_HOME = $javaPath
$androidJar = Join-Path $sdkPath 'platforms/android-36/android.jar'
$tools = Join-Path $sdkPath 'build-tools/36.0.0'
$outputPath = [IO.Path]::GetFullPath($OutputDirectory)
$buildPath = Join-Path $outputPath "build-$PID"
$classesPath = Join-Path $buildPath 'classes'
$dexPath = Join-Path $buildPath 'dex'
New-Item -ItemType Directory -Force $classesPath, $dexPath | Out-Null
$sources = (Get-ChildItem -LiteralPath $sourcePath -Filter '*.java').FullName
Invoke-Checked (Join-Path $javaPath 'bin/javac.exe') (@(
    '-encoding', 'UTF-8', '--release', '8', '-classpath', $androidJar, '-d', $classesPath
) + $sources)
$classes = (Get-ChildItem -LiteralPath $classesPath -Recurse -Filter '*.class').FullName
Invoke-Checked (Join-Path $tools 'd8.bat') (@('--lib', $androidJar, '--min-api', '24', '--output', $dexPath) + $classes)
$unsigned = Join-Path $buildPath 'qa-unsigned.apk'
$aligned = Join-Path $buildPath 'qa-aligned.apk'
Invoke-Checked (Join-Path $tools 'aapt.exe') @('package', '-f', '-M', (Join-Path $sourcePath 'AndroidManifest.xml'), '-I', $androidJar, '-F', $unsigned)
Push-Location -LiteralPath $dexPath
try { Invoke-Checked (Join-Path $tools 'aapt.exe') @('add', $unsigned, 'classes.dex') }
finally { Pop-Location }
Invoke-Checked (Join-Path $tools 'zipalign.exe') @('-f', '4', $unsigned, $aligned)
$apk = Join-Path $outputPath 'native-qa.apk'
# Standard Android development keystore only; never supply production keys.
Invoke-Checked (Join-Path $tools 'apksigner.bat') @('sign', '--ks', $keyPath, '--ks-key-alias', 'androiddebugkey', '--ks-pass', 'pass:android', '--key-pass', 'pass:android', '--out', $apk, $aligned)
Invoke-Checked (Join-Path $tools 'apksigner.bat') @('verify', $apk)
Write-Output "Built QA instrumentation: $apk"
