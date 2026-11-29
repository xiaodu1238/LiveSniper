' 直播哨兵 LiveSentinel - 静默启动（不显示黑窗口）
' 双击本文件即可在后台运行，控制台仍会自动打开浏览器。
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")
sh.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)
sh.Run "python app.py --start", 0, False
