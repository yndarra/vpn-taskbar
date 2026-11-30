' VPN Taskbar: VPN country and split mode on the taskbar.
' Runs without a console window via pyw (Python launcher); falls back to pythonw.
Option Explicit
Dim shell, fso, project, target
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
project = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = project
target = """" & fso.BuildPath(project, "vpn_taskbar.py") & """"
On Error Resume Next
shell.Run "pyw -X utf8 " & target, 0, False
If Err.Number <> 0 Then
    Err.Clear
    shell.Run "pythonw -X utf8 " & target, 0, False
    If Err.Number <> 0 Then
        MsgBox "Python 3.10+ not found (pyw / pythonw). Install it from python.org.", 16, "VPN Taskbar"
    End If
End If
