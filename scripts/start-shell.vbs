' 双击启动模拟器桌面外壳（无黑框）
Dim fso, shell, root
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
shell.CurrentDirectory = root
shell.Run "pythonw.exe """ & root & "\sim_shell.py""", 0, False
