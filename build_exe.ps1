param(
    [switch]$OneFile,
    [switch]$SkipTests,
    [switch]$BuildInstaller
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$pyinstaller = Join-Path $PSScriptRoot ".venv\Scripts\pyinstaller.exe"

if (-not (Test-Path $python)) {
    throw "未找到 .venv\Scripts\python.exe，请先创建虚拟环境并安装依赖 (pip install -r requirements-dev.txt)。"
}
if (-not (Test-Path $pyinstaller)) {
    throw "未找到 .venv\Scripts\pyinstaller.exe，请先安装虚拟环境依赖 (pip install -r requirements-dev.txt)。"
}

# Read APP_VERSION from src/__version__.py
$versionFile = Join-Path $PSScriptRoot "src\__version__.py"
$appVersion = "1.0.0"
if (Test-Path $versionFile) {
    $m = Select-String -Path $versionFile -Pattern 'APP_VERSION\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($m -and $m.Matches.Count -gt 0) {
        $appVersion = $m.Matches[0].Groups[1].Value
    }
}

function Find-InnoSetupCompiler {
    $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    )
    foreach ($p in $candidates) {
        if ($p -and (Test-Path $p)) { return $p }
    }
    return $null
}

Write-Host "=== TimeForge v$appVersion Build (mode: $(if ($OneFile) { 'onefile' } else { 'onedir' })) ==="

if (-not $SkipTests) {
    Write-Host "[1/5] Running pre-build test suite..."
    & $python -m pytest -q
    if ($LASTEXITCODE -ne 0) {
        throw "单元测试未通过，已中止打包 (exit code: $LASTEXITCODE)"
    }
} else {
    Write-Host "[1/5] Skipping pre-build tests (-SkipTests)."
}

Write-Host "[2/5] Cleaning previous build artifacts..."
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $PSScriptRoot "build")
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $PSScriptRoot "dist")

$prevOneFile = $env:TIMEFORGE_ONEFILE
$env:TIMEFORGE_ONEFILE = if ($OneFile) { "1" } else { "0" }
try {
    Write-Host "[3/5] Running PyInstaller..."
    & $pyinstaller --noconfirm --clean (Join-Path $PSScriptRoot "TimeForge.spec")
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller 打包失败，退出码: $LASTEXITCODE"
    }
} finally {
    $env:TIMEFORGE_ONEFILE = $prevOneFile
}

if ($OneFile) {
    $exePath = Join-Path $PSScriptRoot "dist\TimeForge.exe"
    $bundleRoot = $exePath
} else {
    $bundleRoot = Join-Path $PSScriptRoot "dist\TimeForge"
    $exePath = Join-Path $bundleRoot "TimeForge.exe"
}

if (-not (Test-Path $exePath)) {
    throw "未生成目标可执行文件: $exePath"
}

Write-Host "[4/5] Verifying built binary (--version & --smoke-test)..."

function Invoke-ExeCapture {
    param(
        [string]$FilePath,
        [string]$Arguments
    )
    $psi = [System.Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $FilePath
    $psi.Arguments = $Arguments
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
    $psi.StandardErrorEncoding = [System.Text.UTF8Encoding]::new($false)
    $psi.CreateNoWindow = $true

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $proc = [System.Diagnostics.Process]::Start($psi)
    $stdout = $proc.StandardOutput.ReadToEnd()
    $stderr = $proc.StandardError.ReadToEnd()
    $proc.WaitForExit()
    $sw.Stop()
    return [pscustomobject]@{
        ExitCode  = $proc.ExitCode
        StdOut    = $stdout.Trim()
        StdErr    = $stderr.Trim()
        ElapsedMs = [math]::Round($sw.Elapsed.TotalMilliseconds, 1)
    }
}

$verRes = Invoke-ExeCapture -FilePath $exePath -Arguments "--version"
if ($verRes.ExitCode -ne 0 -or $verRes.StdOut -notmatch "TimeForge") {
    throw "TimeForge.exe --version 校验失败 (exit code: $($verRes.ExitCode), out: '$($verRes.StdOut)', err: '$($verRes.StdErr)')"
}
Write-Host "  Version output: $($verRes.StdOut) ($($verRes.ElapsedMs) ms)"

$smokeRes = Invoke-ExeCapture -FilePath $exePath -Arguments "--smoke-test"
if ($smokeRes.ExitCode -ne 0 -or $smokeRes.StdOut -notmatch "SMOKE_TEST_OK") {
    throw "TimeForge.exe --smoke-test 校验失败 (exit code: $($smokeRes.ExitCode), out: '$($smokeRes.StdOut)', err: '$($smokeRes.StdErr)')"
}
$smokeMs = $smokeRes.ElapsedMs
Write-Host "  Smoke test passed: SMOKE_TEST_OK in ${smokeMs} ms"

Write-Host "[5/5] Packaging portable release zip$(if ($BuildInstaller) { ', Inno Setup installer' } else { '' }) & SHA256SUMS.txt..."
$zipName = "TimeForge-$appVersion-win64-portable.zip"
$zipPath = Join-Path $PSScriptRoot "dist\$zipName"

if ($OneFile) {
    $licensePath = Join-Path $PSScriptRoot "THIRD_PARTY_LICENSES.txt"
    $toZip = @($exePath)
    if (Test-Path $licensePath) { $toZip += $licensePath }
    Compress-Archive -Path $toZip -DestinationPath $zipPath -CompressionLevel Optimal -Force
    $bundleMB = [math]::Round((Get-Item $exePath).Length / 1MB, 2)
} else {
    Compress-Archive -Path $bundleRoot -DestinationPath $zipPath -CompressionLevel Optimal -Force
    $dirBytes = (Get-ChildItem -Recurse -File $bundleRoot | Measure-Object -Property Length -Sum).Sum
    $bundleMB = [math]::Round($dirBytes / 1MB, 2)
}

$zipMB = [math]::Round((Get-Item $zipPath).Length / 1MB, 2)
$hashTargets = @($zipPath, $exePath)
$setupPath = $null

if ($BuildInstaller) {
    if ($OneFile) {
        Write-Warning "Inno Setup 安装包依赖 --onedir 目录布局 (dist\TimeForge)，已跳过安装包构建（请去掉 -OneFile 重新运行）。"
    } else {
        $issPath = Join-Path $PSScriptRoot "installer\TimeForge.iss"
        $iscc = Find-InnoSetupCompiler
        if (-not $iscc) {
            Write-Warning "未找到 Inno Setup 6 (ISCC.exe)，已跳过 setup.exe 构建。可通过 'winget install JRSoftware.InnoSetup' 或 'choco install innosetup' 安装后重试。"
        } elseif (-not (Test-Path $issPath)) {
            Write-Warning "未找到安装包脚本: $issPath，已跳过 setup.exe 构建。"
        } else {
            Write-Host "  Building Inno Setup installer via $iscc..."
            & $iscc "/DAppVersion=$appVersion" $issPath
            if ($LASTEXITCODE -ne 0) {
                throw "Inno Setup 编译失败，退出码: $LASTEXITCODE"
            }
            $candidateSetup = Join-Path $PSScriptRoot "dist\TimeForge-$appVersion-win64-setup.exe"
            if (Test-Path $candidateSetup) {
                $setupPath = $candidateSetup
                $hashTargets = @($setupPath) + $hashTargets
            } else {
                throw "Inno Setup 已运行，但未生成目标文件: $candidateSetup"
            }
        }
    }
}

$hashLines = foreach ($t in $hashTargets) {
    $h = (Get-FileHash -Path $t -Algorithm SHA256).Hash.ToLowerInvariant()
    $rel = [System.IO.Path]::GetRelativePath((Join-Path $PSScriptRoot "dist"), $t).Replace("\", "/")
    "$h  $rel"
}
$shaFile = Join-Path $PSScriptRoot "dist\SHA256SUMS.txt"
Set-Content -Path $shaFile -Value $hashLines -Encoding UTF8

Write-Host ""
Write-Host "Build succeeded!"
Write-Host "  Executable : $exePath"
Write-Host "  Bundle size: $bundleMB MB ($(if ($OneFile) { 'onefile' } else { 'onedir uncompressed' }))"
Write-Host "  Portable   : $zipPath ($zipMB MB)"
if ($setupPath) {
    $setupMB = [math]::Round((Get-Item $setupPath).Length / 1MB, 2)
    Write-Host "  Installer  : $setupPath ($setupMB MB)"
}
Write-Host "  Checksums  : $shaFile"
Write-Host "  Smoke-test : ${smokeMs} ms"
