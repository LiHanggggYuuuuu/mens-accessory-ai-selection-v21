$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$selectionPython = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $selectionPython)) {
    throw '缺少项目虚拟环境，请按 docs/web/开发与使用指南.md 完成首次安装。'
}
& $selectionPython -m backend.launcher
if ($LASTEXITCODE -ne 0) { Read-Host '启动失败，请查看上方提示。按回车关闭' }
