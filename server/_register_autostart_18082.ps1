# 1116: autostart for image MCP (18082). 1126: windowless fix (team rule).
# Entry: pythonw.exe directly launches _autostart_18082.py (GUI subsystem, no console).
# Wrapper kills stale listener then spawns feiyu_image_mcp.py with
# DETACHED|NEW_PROCESS_GROUP|CREATE_NO_WINDOW. Never use powershell -WindowStyle Hidden:
# Win11 creates the console first, hides it later -> still flashes ~0.4s and steals focus.
# AtLogOn once, no schedule: wrapper kills old instance, periodic run would interrupt a render.
$ErrorActionPreference = 'Stop'
$name = 'feiyu-image-18082'
$srv  = 'D:\StardewAI\feiyu-pc-body\server'
$pyw  = 'C:\Users\Administrator\AppData\Local\Programs\Python\Python310\pythonw.exe'
$arg  = '-B "' + $srv + '\_autostart_18082.py"'
$act = New-ScheduledTaskAction -Execute $pyw -Argument $arg
$trg = New-ScheduledTaskTrigger -AtLogOn
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero)

if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
Register-ScheduledTask -TaskName $name -Action $act -Trigger $trg -Settings $set -Description 'feiyu image MCP 18082 autostart, windowless pythonw' | Out-Null

# 1126: do NOT Start-ScheduledTask here -- it would kill a running instance (maybe mid-render).
Write-Output ('registered ' + $name + ' Execute=' + $pyw + ' Arg=_autostart_18082.py')
