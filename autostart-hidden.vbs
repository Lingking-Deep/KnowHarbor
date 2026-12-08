' KnowHarbor autostart hidden launcher
' Same rationale as watchdog-hidden.vbs: wscript.exe is a GUI host, so no console
' window is created when the logon task fires.
' ASCII only on purpose: the Chinese project path is derived at run time.

Option Explicit
Dim fso, sh, root, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden" & _
      " -File """ & root & "\autostart.ps1"" -Root """ & root & """"
sh.Run cmd, 0, False
