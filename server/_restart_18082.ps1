$ErrorActionPreference = 'Stop'
# 1111: 双实例事故修复(os 实锤)。Python 的 allow_reuse_address 让**同一端口能起两个
# 实例**, 请求随机分配 → 空响应/连接重置/后处理没跑。这里强制只留一个:
#   1) 先按端口找 LISTEN 的 PID 全杀
#   2) 再按命令行兜底扫 python feiyu_image_mcp.py(端口检查漏掉的幽灵进程)
#   3) 起新实例后**必须**只有一个 LISTEN, 多于一个直接报错退出, 绝不装作成功
$srv = 'D:\StardewAI\feiyu-pc-body\server'
$pre = @(Get-NetTCPConnection -LocalPort 18082 -State Listen -ErrorAction SilentlyContinue)
if ($pre) {
    $pre | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object {
        Write-Output ('kill listener pid=' + $_)
        Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Output 'no listener'
}
# 幽灵进程: 命令行含模块名但没抢到端口(不会出现在 LISTEN 列表里)
$ghosts = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*feiyu_image_mcp*' })
foreach ($g in $ghosts) {
    Write-Output ('kill ghost pid=' + $g.ProcessId)
    Stop-Process -Id $g.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 800

$left = @(Get-NetTCPConnection -LocalPort 18082 -State Listen -ErrorAction SilentlyContinue)
$leftG = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*feiyu_image_mcp*' })
if ($left.Count -gt 0 -or $leftG.Count -gt 0) {
    Write-Output 'ABORT: 旧实例没杀干净, 拒绝起新实例(否则又是双实例)'
    exit 1
}

Start-Process -FilePath 'python' `
    -ArgumentList '-B', 'feiyu_image_mcp.py' `
    -WorkingDirectory $srv `
    -WindowStyle Hidden `
    -RedirectStandardOutput ($srv + '\_mcp_18082.out') `
    -RedirectStandardError ($srv + '\_mcp_18082.err')
Write-Output 'started'
Start-Sleep -Seconds 3

$l = @(Get-NetTCPConnection -LocalPort 18082 -State Listen -ErrorAction SilentlyContinue)
if ($l.Count -eq 0) {
    Write-Output 'NOT LISTENING'
    Get-Content ($srv + '\_mcp_18082.err') -Tail 8
    exit 1
}
if ($l.Count -gt 1) {
    Write-Output ('ABORT: 端口上有 ' + $l.Count + ' 个 LISTEN, 双实例!')
    exit 1
}
Write-Output ('OK single listener pid=' + ($l | Select-Object -ExpandProperty OwningProcess -Unique))
