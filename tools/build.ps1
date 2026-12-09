param([string]$Python = "python", [string]$InnoCompiler = "", [string]$Output = "")
$ErrorActionPreference = "Stop"
$sourceRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $Output) { $Output = Join-Path $sourceRoot "build-output" }
$Output = [IO.Path]::GetFullPath($Output)
$dist = Join-Path $Output "dist"
$stage = Join-Path $dist "LumaFrameStudio"
$specRoot = $Output
$temporarySpec = $false
Push-Location -LiteralPath $sourceRoot
try {
    $modelPack = Join-Path $sourceRoot "assets/models/LumaFrame-Cinema-LUT-v1.zip"
    & $Python -c "import sys; from cinema_lut import verify_pack; verify_pack(sys.argv[1])" $modelPack
    if ($LASTEXITCODE) { throw "Missing or invalid bundled cinema model." }
    foreach ($item in @("bin/ffmpeg.exe","bin/ffprobe.exe","bin/dovi_tool.exe","bin/hdr10plus_tool.exe","bin/mkvtoolnix/mkvmerge.exe","bin/mkvtoolnix/mkvextract.exe","bin/mkvtoolnix/mkvpropedit.exe","bin/nvenc/NVEncC64.exe")) {
        if (-not (Test-Path -LiteralPath $item)) { throw "Missing $item. Run python tools/fetch_tools.py first." }
    }
    & $Python -B tools/build_light.py --ensure
    if ($LASTEXITCODE) { throw "Light helper build/verification failed. Run python tools/build_light.py." }
    $gpl = Get-FileHash -LiteralPath (Join-Path $sourceRoot "licenses/FFmpeg.txt") -Algorithm SHA256
    if ($gpl.Hash -ne "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903") {
        throw "Missing or altered GPLv3 license for the light helper."
    }
    $felDir = Join-Path $sourceRoot "bin/fel"
    $felManifest = Get-Content -LiteralPath (Join-Path $felDir "runtime-sha256.json") -Raw | ConvertFrom-Json
    foreach ($name in @("python.exe","python312.dll","python312.zip","vapoursynth.dll","vapoursynth.pyd","ffms2.dll","felbaker.dll")) {
        if (-not $felManifest.PSObject.Properties[$name]) { throw "Incomplete FEL runtime manifest: $name. Run tools/fetch_fel.py." }
    }
    foreach ($entry in $felManifest.PSObject.Properties) {
        if ([IO.Path]::GetFileName($entry.Name) -ne $entry.Name) { throw "Unexpected FEL runtime filename." }
        $file = Join-Path $felDir $entry.Name
        if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $entry.Value) { throw "FEL runtime checksum mismatch: $file" }
    }
    if ([IO.Path]::GetPathRoot($sourceRoot) -ne [IO.Path]::GetPathRoot($Output)) {
        # PyInstaller makes script paths relative to the spec, even across drive letters.
        $specRoot = Join-Path $sourceRoot ("build-output/spec-" + [Guid]::NewGuid().ToString("N"))
        [IO.Directory]::CreateDirectory($specRoot) | Out-Null
        $temporarySpec = $true
    }
    $params = @("-m","PyInstaller","--noconfirm","--onedir","--windowed","--noupx",
        "--contents-directory",".","--name","LumaFrameStudio","--icon",(Join-Path $sourceRoot "assets/icon.ico"),
        "--distpath",$dist,"--workpath",(Join-Path $Output "cache"),"--specpath",$specRoot,
        "--hidden-import","ctypes.util","--hidden-import","importlib.resources",
        "--hidden-import","inspect","--hidden-import","numbers","--hidden-import","dataclasses",
        "--hidden-import","typing","--hidden-import","platform","--hidden-import","glob","main.py")
    & $Python @params
    if ($LASTEXITCODE) { throw "PyInstaller failed ($LASTEXITCODE)" }
    foreach ($dir in @("assets","shaders","bin","licenses","docs")) {
        Copy-Item -LiteralPath (Join-Path $sourceRoot $dir) -Destination $stage -Recurse -Force
    }
    foreach ($name in @("README.md","THIRD_PARTY.md","LICENSE")) {
        if (Test-Path -LiteralPath $name) { Copy-Item -LiteralPath $name -Destination $stage -Force }
    }
    # Ship the independent GPL helper's complete source alongside its license.
    $lightSource = Join-Path $stage "licenses/light-source"
    New-Item -ItemType Directory -Path $lightSource -Force | Out-Null
    foreach ($name in @("light_native.c","build_light.py")) {
        Copy-Item -LiteralPath (Join-Path $sourceRoot "tools/$name") -Destination $lightSource -Force
    }
    $gpuSources = Join-Path $lightSource "light_gpu"
    New-Item -ItemType Directory -Path $gpuSources -Force | Out-Null
    Get-ChildItem -LiteralPath (Join-Path $sourceRoot "tools/light_gpu") -File | Copy-Item -Destination $gpuSources -Force
    & $Python -B tools/build_light.py --verify --dest $stage
    if ($LASTEXITCODE) { throw "The staged light helper did not pass verification." }
    if ($InnoCompiler) {
        # Inno obtains this exact shared build from upstream. Do not remove a
        # similarly named library from NVEnc, FEL, or the source checkout.
        $lightRuntime = Join-Path $Output "light-runtime"
        New-Item -ItemType Directory -Path $lightRuntime -Force | Out-Null
        foreach ($name in @("avcodec-62.dll","avfilter-11.dll","avformat-62.dll","avutil-60.dll","swresample-6.dll","swscale-9.dll")) {
            Move-Item -LiteralPath (Join-Path $stage "bin/light/$name") -Destination (Join-Path $lightRuntime $name) -Force
        }
        & $InnoCompiler ("/DStageDir="+$stage) ("/O"+$Output) (Join-Path $PSScriptRoot "installer.iss")
        if ($LASTEXITCODE) { throw "Inno Setup failed ($LASTEXITCODE)" }
    }
} finally {
    if ($temporarySpec) {
        [IO.File]::Delete((Join-Path $specRoot "LumaFrameStudio.spec"))
        [IO.Directory]::Delete($specRoot)
    }
    Pop-Location
}
