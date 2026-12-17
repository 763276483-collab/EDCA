Option Explicit
Dim shell, fso, scriptDir, appDir, bgVbs, url, i, edgePath1, edgePath2

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
appDir = fso.GetParentFolderName(scriptDir)
bgVbs = scriptDir & "\launch_bg.vbs"
url = "http://127.0.0.1:47920"

Function IsAlive(targetUrl)
  IsAlive = False
  On Error Resume Next
  Dim http, st
  Set http = CreateObject("WinHttp.WinHttpRequest.5.1")
  http.SetProxy 1
  http.SetTimeouts 500, 500, 500, 500
  http.Open "GET", targetUrl, False
  http.Send
  If Err.Number = 0 Then
    st = http.Status
    If Err.Number = 0 Then
      If st = 200 Then IsAlive = True
    End If
  End If
  On Error GoTo 0
End Function

If Not IsAlive(url & "/api/health") Then
  shell.Run "wscript.exe //B //Nologo """ & bgVbs & """", 0, False
  For i = 1 To 40
    WScript.Sleep 150
    If IsAlive(url & "/api/health") Then Exit For
  Next
End If

edgePath1 = shell.ExpandEnvironmentStrings("%ProgramFiles(x86)%") & "\Microsoft\Edge\Application\msedge.exe"
edgePath2 = shell.ExpandEnvironmentStrings("%ProgramFiles%") & "\Microsoft\Edge\Application\msedge.exe"

If fso.FileExists(edgePath1) Then
  shell.Run """" & edgePath1 & """ --app=" & url & " --window-size=1280,820", 1, False
ElseIf fso.FileExists(edgePath2) Then
  shell.Run """" & edgePath2 & """ --app=" & url & " --window-size=1280,820", 1, False
Else
  shell.Run url, 1, False
End If
