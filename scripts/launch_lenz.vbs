Option Explicit

Dim fileSystem, shell, processEnvironment
Dim scriptDirectory, projectDirectory
Dim localPython, localPythonConsole, pythonPath, command, preflightCommand
Dim preflightExitCode

Set fileSystem = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDirectory = fileSystem.GetParentFolderName(WScript.ScriptFullName)
projectDirectory = fileSystem.GetParentFolderName(scriptDirectory)
localPython = fileSystem.BuildPath(projectDirectory, ".venv\Scripts\pythonw.exe")
localPythonConsole = fileSystem.BuildPath(projectDirectory, ".venv\Scripts\python.exe")

If fileSystem.FileExists(localPython) And fileSystem.FileExists(localPythonConsole) Then
    pythonPath = localPython
Else
    MsgBox "LENZ is not installed yet. Run setup_lenz.bat once.", _
        vbExclamation, "LENZ"
    WScript.Quit 1
End If

Set processEnvironment = shell.Environment("Process")
processEnvironment("PYTHONPATH") = fileSystem.BuildPath(projectDirectory, "src")
If Len(processEnvironment("MPLCONFIGDIR")) = 0 Then
    processEnvironment("MPLCONFIGDIR") = fileSystem.BuildPath(projectDirectory, ".tmp\matplotlib")
End If
shell.CurrentDirectory = projectDirectory

preflightCommand = """" & localPythonConsole & """ -m lenz.preflight"
preflightExitCode = shell.Run(preflightCommand, 0, True)
If preflightExitCode <> 0 Then
    MsgBox "LENZ did not pass its startup checks. Run setup_lenz.bat to repair this copy.", _
        vbExclamation, "LENZ"
    WScript.Quit preflightExitCode
End If

command = """" & pythonPath & """ -m lenz"
shell.Run command, 0, False
