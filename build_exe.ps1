$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$pyinstaller = Join-Path $PSScriptRoot ".venv\Scripts\pyinstaller.exe"
if (-not (Test-Path $pyinstaller)) {
    throw "未找到 .venv\Scripts\pyinstaller.exe，请先安装虚拟环境依赖。"
}

Write-Host "Cleaning previous build artifacts..."
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $PSScriptRoot "build")
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $PSScriptRoot "dist")

Write-Host "Building TimeForge.exe..."
& $pyinstaller --noconfirm --clean (Join-Path $PSScriptRoot "TimeForge.spec")
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller 打包失败，退出码: $LASTEXITCODE"
}

$exePath = Join-Path $PSScriptRoot "dist\TimeForge.exe"
if (-not (Test-Path $exePath)) {
    throw "未生成目标文件: $exePath"
}

$sizeMB = [math]::Round((Get-Item $exePath).Length / 1MB, 2)
Write-Host "Build succeeded: $exePath ($sizeMB MB)"
