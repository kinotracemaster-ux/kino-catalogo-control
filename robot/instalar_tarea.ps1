# Crea (o reemplaza) la tarea programada que arranca el robot al iniciar sesion en Windows.
# Uso:  powershell -ExecutionPolicy Bypass -File robot\instalar_tarea.ps1
# Quitarla:  Unregister-ScheduledTask -TaskName "Kino Robot Google Fotos" -Confirm:$false
$vbs = Join-Path $PSScriptRoot "iniciar_robot_oculto.vbs"
$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
Register-ScheduledTask -TaskName "Kino Robot Google Fotos" -Action $action -Trigger $trigger -Settings $settings `
    -Description "Quita/pone fotos agotadas en los albumes de Google Fotos (kino-catalogo-control)" -Force | Out-Null
Write-Output "Tarea 'Kino Robot Google Fotos' creada. Arranca al iniciar sesion; para arrancarla ya: Start-ScheduledTask -TaskName 'Kino Robot Google Fotos'"
