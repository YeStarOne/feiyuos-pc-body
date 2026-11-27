$ErrorActionPreference = 'Stop'
# 1126: 三形态+纯净道改造后的无窗重启(团队铁律: pythonw.exe, 零控制台闪窗)。
# 旧 _restart_18082.ps1 用 python.exe + -WindowStyle Hidden 会闪窗, 不用它。
$srv = 'D:\StardewAI\feiyu-pc-body\server'
$pyw = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python310\pythonw.exe'

$pre = @(Get-NetTCPConnection -LocalPort 18082 -State Listen -ErrorAction SilentlyContinue)
if ($pre) {
    $pre | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object {
        Write-Output ('kill listener pid=' + $_)
        Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Output 'no listener'
}
$ghosts = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*feiyu_image_mcp*' })
foreach ($g in $ghosts) {
    Write-Output ('kill ghost pid=' + $g.ProcessId)
    Stop-Process -Id $g.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 800

$left = @(Get-NetTCPConnection -LocalPort 18082 -State Listen -ErrorAction SilentlyContinue)
if ($left.Count -gt 0) {
    Write-Output 'ABORT: 旧实例没杀干净'
    exit 1
}
$p = Start-Process -FilePath $pyw -ArgumentList '-B', 'feiyu_image_mcp.py' `
    -WorkingDirectory $srv -PassThru
Write-Output ('started pythonw pid=' + $p.Id)
