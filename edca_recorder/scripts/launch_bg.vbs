Option Explicit
Dim shell, fso, scriptDir, appDir, nodeExe, serverJs, cmd

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
appDir = fso.GetParentFolderName(scriptDir)
serverJs = appDir & "\server.cjs"

Function FindNode()
  Dim candidate
  candidate = shell.ExpandEnvironmentStrings("%USERPROFILE%") & "\.ai-manager\runtimes\node\24.22.0\node.exe"
  If fso.FileExists(candidate) Then
    FindNode = """" & candidate & """"
  Else
    FindNode = "node.exe"
  End If
End Function

' server.cjs handles EADDRINUSE gracefully and exits 0 if already running
nodeExe = FindNode()
shell.CurrentDirectory = appDir
cmd = nodeExe & " """ & serverJs & """"
shell.Run cmd, 0, False
