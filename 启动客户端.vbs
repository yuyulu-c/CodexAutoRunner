Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = "pythonw.exe"
shell.CurrentDirectory = baseDir
shell.Run """" & pyw & """ """ & baseDir & "\codex_client.pyw""", 0, False
