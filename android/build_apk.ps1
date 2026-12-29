param(
    [string]$ToolchainRoot = $env:PARA_ANDROID_TOOLCHAIN,
    [string]$AndroidHome = $(if ($env:ANDROID_HOME) { $env:ANDROID_HOME } else { $env:ANDROID_SDK_ROOT }),
    [string]$JavaHome = $env:JAVA_HOME,
    [string]$KeystorePath = $env:PARA_KEYSTORE_PATH,
    [string]$KeyPassFile = $env:PARA_KEYPASS_FILE,
    [string]$KeyAlias = $(if ($env:PARA_KEY_ALIAS) { $env:PARA_KEY_ALIAS } else { "para-release" }),
    [string]$OutputApk = ""
)

$ErrorActionPreference = "Stop"

$AndroidDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ParaDir = Split-Path -Parent $AndroidDir

function Find-Exe {
    param([string[]]$Candidates, [string]$FallbackName)
    foreach ($c in $Candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    if ($FallbackName) {
        $cmd = Get-Command $FallbackName -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    return $null
}

# Resolve JDK 17 tools
$JdkBinCandidates = @()
if ($JavaHome) { $JdkBinCandidates += (Join-Path $JavaHome "bin") }
if ($ToolchainRoot) {
    $JdkBinCandidates += (Join-Path $ToolchainRoot "jdk17\bin")
    $JdkBinCandidates += (Join-Path $ToolchainRoot "jdk\bin")
}

$JavaExe = Find-Exe ($JdkBinCandidates | ForEach-Object { Join-Path $_ "java.exe" }) "java"
$JavacExe = Find-Exe ($JdkBinCandidates | ForEach-Object { Join-Path $_ "javac.exe" }) "javac"
$KeytoolExe = Find-Exe ($JdkBinCandidates | ForEach-Object { Join-Path $_ "keytool.exe" }) "keytool"

# Resolve Android SDK directory
$SdkCandidates = @()
if ($AndroidHome) { $SdkCandidates += $AndroidHome }
if ($ToolchainRoot) { $SdkCandidates += (Join-Path $ToolchainRoot "android_sdk") }
$SdkDir = $SdkCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

$BuildTools = $null
if ($SdkDir) {
    $btRoot = Join-Path $SdkDir "build-tools"
    if (Test-Path $btRoot) {
        $BuildTools = Get-ChildItem -Path $btRoot -Directory | Sort-Object Name -Descending | Select-Object -First 1 -ExpandProperty FullName
    }
}

$Aapt2Exe = if ($BuildTools) { Join-Path $BuildTools "aapt2.exe" } else { $null }
$ZipalignExe = if ($BuildTools) { Join-Path $BuildTools "zipalign.exe" } else { $null }
$D8Jar = if ($BuildTools) { Join-Path $BuildTools "lib\d8.jar" } else { $null }
$ApksignerJar = if ($BuildTools) { Join-Path $BuildTools "lib\apksigner.jar" } else { $null }
$AndroidJar = if ($SdkDir) { Join-Path $SdkDir "platforms\android-35\android.jar" } else { $null }

$ParaPython = Find-Exe @(
    (Join-Path $ParaDir ".venv\Scripts\python.exe"),
    (Join-Path $ParaDir ".venv\bin\python")
) "python"

$Missing = @()
if (-not $JavaExe -or -not (Test-Path $JavaExe)) { $Missing += "java (JDK 17+)" }
if (-not $JavacExe -or -not (Test-Path $JavacExe)) { $Missing += "javac (JDK 17+)" }
if (-not $KeytoolExe -or -not (Test-Path $KeytoolExe)) { $Missing += "keytool (JDK 17+)" }
if (-not $SdkDir) { $Missing += "Android SDK (set ANDROID_HOME or PARA_ANDROID_TOOLCHAIN)" }
if (-not $Aapt2Exe -or -not (Test-Path $Aapt2Exe)) { $Missing += "build-tools aapt2" }
if (-not $ZipalignExe -or -not (Test-Path $ZipalignExe)) { $Missing += "build-tools zipalign" }
if (-not $D8Jar -or -not (Test-Path $D8Jar)) { $Missing += "build-tools lib/d8.jar" }
if (-not $ApksignerJar -or -not (Test-Path $ApksignerJar)) { $Missing += "build-tools lib/apksigner.jar" }
if (-not $AndroidJar -or -not (Test-Path $AndroidJar)) { $Missing += "platforms/android-35/android.jar" }
if (-not $ParaPython) { $Missing += "python (with Pillow)" }

if ($Missing.Count -gt 0) {
    Write-Host "ERROR: Missing required Android build tools:" -ForegroundColor Red
    foreach ($m in $Missing) { Write-Host "  - $m" -ForegroundColor Red }
    Write-Host ""
    Write-Host "How to fix:" -ForegroundColor Yellow
    Write-Host "  1. Install JDK 17 (e.g. Eclipse Temurin) and set JAVA_HOME."
    Write-Host "  2. Install Android SDK Command-Line Tools, then run:"
    Write-Host "     sdkmanager `"platforms;android-35`" `"build-tools;35.0.0`""
    Write-Host "  3. Set ANDROID_HOME (or PARA_ANDROID_TOOLCHAIN containing jdk17\ and android_sdk\)."
    Write-Host "  4. Ensure Python environment has Pillow installed (uv sync)."
    exit 1
}

$ResDir = Join-Path $AndroidDir "res"
$SrcDir = Join-Path $AndroidDir "src"
$ManifestPath = Join-Path $AndroidDir "AndroidManifest.xml"
$BuildDir = Join-Path $AndroidDir "build"
$ObjDir = Join-Path $BuildDir "obj"
$GenDir = Join-Path $BuildDir "gen"
$ClassesDir = Join-Path $BuildDir "classes"
$DexDir = Join-Path $BuildDir "dex"

$DataDir = Join-Path $ParaDir "data"
if (-not $KeystorePath) { $KeystorePath = Join-Path $DataDir "para-release.jks" }
if (-not $KeyPassFile) { $KeyPassFile = Join-Path $DataDir "para-release.pass" }
$FinalApk = if ($OutputApk) { $OutputApk } else { Join-Path $BuildDir "Para.apk" }

$CompiledResZip = Join-Path $ObjDir "compiled_res.zip"
$UnalignedApk = Join-Path $ObjDir "Para-unaligned.apk"
$AlignedApk = Join-Path $ObjDir "Para-aligned.apk"

function Assert-Ok($Step) {
    if ($LASTEXITCODE -ne 0) {
        throw "Build step failed ($Step) with exit code $LASTEXITCODE"
    }
}

Write-Host "[1/8] Generating launcher icons..."
& $ParaPython (Join-Path $AndroidDir "gen_icons.py")
Assert-Ok "gen_icons"

Write-Host "[2/8] Ensuring release keystore..."
$KsParent = Split-Path -Parent $KeystorePath
if ($KsParent -and -not (Test-Path $KsParent)) {
    New-Item -ItemType Directory -Force -Path $KsParent | Out-Null
}
if (-not (Test-Path $KeystorePath)) {
    $rng = New-Object System.Security.Cryptography.RNGCryptoServiceProvider
    $bytes = New-Object byte[] 24
    $rng.GetBytes($bytes)
    $pass = [Convert]::ToBase64String($bytes).Replace("/", "_").Replace("+", "-").Replace("=", "")
    $PassParent = Split-Path -Parent $KeyPassFile
    if ($PassParent -and -not (Test-Path $PassParent)) {
        New-Item -ItemType Directory -Force -Path $PassParent | Out-Null
    }
    [System.IO.File]::WriteAllText($KeyPassFile, $pass, [System.Text.Encoding]::ASCII)

    & $KeytoolExe -genkeypair `
        -keystore $KeystorePath `
        -storetype PKCS12 `
        -alias $KeyAlias `
        -keyalg RSA `
        -keysize 2048 `
        -validity 10000 `
        -dname "CN=Para Public Release, O=Para, C=TW" `
        "-storepass:file" $KeyPassFile `
        "-keypass:file" $KeyPassFile
    Assert-Ok "keytool"
} elseif (-not (Test-Path $KeyPassFile)) {
    throw "Keystore exists at $KeystorePath but password file $KeyPassFile is missing."
}

Write-Host "[3/8] Cleaning build directories..."
if (Test-Path $ObjDir) { Remove-Item -Recurse -Force $ObjDir }
if (Test-Path $GenDir) { Remove-Item -Recurse -Force $GenDir }
if (Test-Path $ClassesDir) { Remove-Item -Recurse -Force $ClassesDir }
if (Test-Path $DexDir) { Remove-Item -Recurse -Force $DexDir }
New-Item -ItemType Directory -Force -Path $BuildDir, $ObjDir, $GenDir, $ClassesDir, $DexDir | Out-Null

$OutParent = Split-Path -Parent $FinalApk
if ($OutParent -and -not (Test-Path $OutParent)) {
    New-Item -ItemType Directory -Force -Path $OutParent | Out-Null
}

Write-Host "[4/8] Running aapt2 compile and link..."
& $Aapt2Exe compile --dir $ResDir -o $CompiledResZip
Assert-Ok "aapt2 compile"

& $Aapt2Exe link `
    -o $UnalignedApk `
    -I $AndroidJar `
    --manifest $ManifestPath `
    --java $GenDir `
    --min-sdk-version 30 `
    --target-sdk-version 35 `
    --auto-add-overlay `
    $CompiledResZip
Assert-Ok "aapt2 link"

Write-Host "[5/8] Compiling Java sources (JDK 17)..."
$JavaFiles = @()
$JavaFiles += Get-ChildItem -Path $GenDir -Recurse -Filter "*.java" | ForEach-Object { $_.FullName }
$JavaFiles += Get-ChildItem -Path $SrcDir -Recurse -Filter "*.java" | ForEach-Object { $_.FullName }

& $JavacExe --release 17 -encoding UTF-8 -Xlint:deprecation -classpath $AndroidJar -d $ClassesDir @JavaFiles
Assert-Ok "javac"

Write-Host "[6/8] Converting bytecode to DEX (d8)..."
$ClassFiles = Get-ChildItem -Path $ClassesDir -Recurse -Filter "*.class" | ForEach-Object { $_.FullName }
& $JavaExe -cp $D8Jar com.android.tools.r8.D8 `
    --release `
    --min-api 30 `
    --lib $AndroidJar `
    --output $DexDir `
    @ClassFiles
Assert-Ok "d8"

Write-Host "[7/8] Packaging classes.dex, aligning, and signing APK..."
& $ParaPython -c "import zipfile, sys; z = zipfile.ZipFile(sys.argv[1], 'a'); z.write(sys.argv[2], 'classes.dex', compress_type=zipfile.ZIP_STORED); z.close()" $UnalignedApk (Join-Path $DexDir "classes.dex")
Assert-Ok "pack classes.dex"

& $ZipalignExe -p -f 4 $UnalignedApk $AlignedApk
Assert-Ok "zipalign"

& $JavaExe -jar $ApksignerJar sign `
    --ks $KeystorePath `
    --ks-key-alias $KeyAlias `
    --ks-pass "file:$KeyPassFile" `
    --min-sdk-version 30 `
    --v1-signing-enabled true `
    --v2-signing-enabled true `
    --v3-signing-enabled true `
    --out $FinalApk `
    $AlignedApk
Assert-Ok "apksigner sign"

Write-Host "[8/8] Verifying signed APK..."
& $JavaExe -jar $ApksignerJar verify --verbose --print-certs $FinalApk
Assert-Ok "apksigner verify"

Write-Host "--- AAPT2 BADGING ---"
& $Aapt2Exe dump badging $FinalApk
Assert-Ok "aapt2 dump badging"

Write-Host "--- SHARE ACTIVITY INTENT FILTER CHECK ---"
$ManifestTree = & $Aapt2Exe dump xmltree $FinalApk --file AndroidManifest.xml
Assert-Ok "aapt2 dump xmltree"
$ManifestTree | Select-String -Pattern "ShareActivity|ACTION_SEND|android.intent.action.SEND|text/plain|excludeFromRecents|noHistory|minSdkVersion|targetSdkVersion"

$ApkItem = Get-Item $FinalApk
Write-Host ("SUCCESS: {0} ({1:N0} bytes)" -f $ApkItem.FullName, $ApkItem.Length)
