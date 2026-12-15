' Lanza iniciar_robot.cmd sin ventana (la usa la tarea programada).
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
CreateObject("WScript.Shell").Run """" & dir & "\iniciar_robot.cmd""", 0, False
