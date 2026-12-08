' KnowHarbor watchdog hidden launcher
' Purpose: Task Scheduler runs this with wscript.exe (a GUI host), so NO console
'          window is ever created. Launching powershell.exe directly from a task
'          with LogonType=Interactive makes Windows create a conhost window first
'          and only then hide it, which shows up as a screen flash every minute.
'          -WindowStyle Hidden cannot fix that; this wrapper does.
' ASCII only on purpose: the Chinese project path is derived at run time from this
' file's own location, so no non-ASCII literal can be mangled by the VBS parser.

Option Explicit
Dim fso, sh, root, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden" & _
      " -File """ & root & "\watchdog.ps1"" -Root """ & root & """"
' 0 = SW_HIDE, False = do not wait
sh.Run cmd, 0, False
