Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonwPath = scriptDir & "\.venv\Scripts\pythonw.exe"
pythonPath = scriptDir & "\.venv\Scripts\python.exe"
launcherPath = scriptDir & "\launcher_gui.py"

If fso.FileExists(pythonwPath) Then
    shell.Run """" & pythonwPath & """ """ & launcherPath & """", 0, False
Else
    shell.Run """" & pythonPath & """ """ & launcherPath & """", 0, False
End If
