# 1126: 给 feiyu 生图台(18084, 人工用的网页界面)补开机自启。
#
# 铁律相关：Execute 必须是 **pythonw.exe**(GUI 子系统，自身无控制台) ——
#   不用 powershell.exe / cmd / python.exe 包一层，也不会闪窗。
#   (对比: _register_autostart_18082.ps1 用的是 powershell.exe -WindowStyle Hidden，
#    那一条在 Win11 交给 Windows Terminal 托管时会闪 ~0.4s —— 本次不动它，另案。)
# 不设周期：脚本是常驻 HTTP 服务，端口 18084 被占时新实例自己识别出"已有实例"并 exit 0，
#   所以计划任务重复拉起不会记失败，也不会双实例抢端口。
# ExecutionTimeLimit = 0 = 不限时，否则默认 3 天会把服务杀掉。
$ErrorActionPreference = 'Stop'
$name = 'feiyu-image-ui-18084'
$srv  = 'D:\StardewAI\feiyu-pc-body\server'
$pyw  = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python310\pythonw.exe'

if (-not (Test-Path $pyw)) { throw "找不到 pythonw.exe: $pyw" }

$act = New-ScheduledTaskAction -Execute $pyw `
    -Argument ('-B "' + $srv + '\feiyu_image_ui.py"') `
    -WorkingDirectory $srv
$trg = New-ScheduledTaskTrigger -AtLogOn
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
Register-ScheduledTask -TaskName $name -Action $act -Trigger $trg -Settings $set `
    -Description 'feiyu 生图台 18084 (feiyu_image_ui.py) 登录后自启; pythonw 无窗; 端口占用=已有实例' | Out-Null

$t = Get-ScheduledTask -TaskName $name
$i = Get-ScheduledTaskInfo -TaskName $name
$l = @(Get-NetTCPConnection -LocalPort 18084 -State Listen -ErrorAction SilentlyContinue)
Write-Output ('task=' + $t.State + ' execute=' + $t.Actions[0].Execute)
Write-Output ('listeners=' + $l.Count)
if ($l.Count -ge 1) { Write-Output ('pid=' + ($l.OwningProcess | Select-Object -Unique)) }
