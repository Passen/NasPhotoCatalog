// Minimal native Win32 process supervisor (compiled via built-in .NET 4.0 csc.exe as /target:winexe).
// Launches the Python backend completely hidden (zero CMD window) inside a Windows Job Object with
// JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE so the entire Python process tree is guaranteed to terminate
// immediately if Electron exits or crashes (zero orphan processes).
using System;
using System.Runtime.InteropServices;
using System.Text;

static class BackendHost
{
    private const uint CREATE_SUSPENDED = 0x00000004;
    private const uint CREATE_NO_WINDOW = 0x08000000;
    private const uint STARTF_USESTDHANDLES = 0x00000100;
    private const int STD_INPUT_HANDLE = -10;
    private const int STD_OUTPUT_HANDLE = -11;
    private const int STD_ERROR_HANDLE = -12;
    private const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
    private const int JobObjectExtendedLimitInformation = 9;
    private const uint SYNCHRONIZE = 0x00100000;
    private const uint INFINITE = 0xFFFFFFFF;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct STARTUPINFO
    {
        public uint cb;
        public string lpReserved;
        public string lpDesktop;
        public string lpTitle;
        public uint dwX;
        public uint dwY;
        public uint dwXSize;
        public uint dwYSize;
        public uint dwXCountChars;
        public uint dwYCountChars;
        public uint dwFillAttribute;
        public uint dwFlags;
        public short wShowWindow;
        public short cbReserved2;
        public IntPtr lpReserved2;
        public IntPtr hStdInput;
        public IntPtr hStdOutput;
        public IntPtr hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct PROCESS_INFORMATION
    {
        public IntPtr hProcess;
        public IntPtr hThread;
        public uint dwProcessId;
        public uint dwThreadId;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_BASIC_LIMIT_INFORMATION
    {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct IO_COUNTERS
    {
        public ulong ReadOperationCount;
        public ulong WriteOperationCount;
        public ulong OtherOperationCount;
        public ulong ReadTransferCount;
        public ulong WriteTransferCount;
        public ulong OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateJobObject(IntPtr lpJobAttributes, string lpName);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(IntPtr hJob, int infoType, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION lpJobObjectInfo, uint cbJobObjectInfoLength);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(IntPtr hJob, IntPtr hProcess);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool CreateProcess(
        string lpApplicationName,
        StringBuilder lpCommandLine,
        IntPtr lpProcessAttributes,
        IntPtr lpThreadAttributes,
        bool bInheritHandles,
        uint dwCreationFlags,
        IntPtr lpEnvironment,
        string lpCurrentDirectory,
        ref STARTUPINFO lpStartupInfo,
        out PROCESS_INFORMATION lpProcessInformation);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint ResumeThread(IntPtr hThread);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateJobObject(IntPtr hJob, uint uExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr OpenProcess(uint dwDesiredAccess, bool bInheritHandle, uint dwProcessId);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint WaitForMultipleObjects(uint nCount, IntPtr[] lpHandles, bool bWaitAll, uint dwMilliseconds);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr GetStdHandle(int nStdHandle);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool CloseHandle(IntPtr hObject);

    static string QuoteArg(string arg)
    {
        if (string.IsNullOrEmpty(arg)) return "\"\"";
        bool needQuotes = false;
        foreach (char c in arg)
        {
            if (char.IsWhiteSpace(c) || c == '"') { needQuotes = true; break; }
        }
        if (!needQuotes) return arg;
        var sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        foreach (char c in arg)
        {
            if (c == '\\')
            {
                backslashes++;
            }
            else if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
            }
            else
            {
                if (backslashes > 0) { sb.Append('\\', backslashes); backslashes = 0; }
                sb.Append(c);
            }
        }
        if (backslashes > 0) sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }

    static int Main(string[] args)
    {
        // Usage: BackendHost.exe --parent-pid <pid> --cwd <dir> -- <executable> [args...]
        uint parentPid = 0;
        string cwd = Environment.CurrentDirectory;
        int cmdStart = -1;

        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--")
            {
                cmdStart = i + 1;
                break;
            }
            if (args[i] == "--parent-pid" && i + 1 < args.Length)
            {
                uint.TryParse(args[++i], out parentPid);
            }
            else if (args[i] == "--cwd" && i + 1 < args.Length)
            {
                cwd = args[++i];
            }
        }

        if (cmdStart < 0 || cmdStart >= args.Length)
        {
            Console.Error.WriteLine("BackendHost usage: BackendHost.exe [--parent-pid PID] [--cwd DIR] -- <exe> [args...]");
            return 2;
        }

        IntPtr hParent = IntPtr.Zero;
        if (parentPid > 0)
        {
            hParent = OpenProcess(SYNCHRONIZE, false, parentPid);
            if (hParent == IntPtr.Zero)
            {
                // Parent already gone
                return 0;
            }
        }

        IntPtr hJob = CreateJobObject(IntPtr.Zero, null);
        if (hJob == IntPtr.Zero)
        {
            Console.Error.WriteLine("CreateJobObject failed: " + Marshal.GetLastWin32Error());
            if (hParent != IntPtr.Zero) CloseHandle(hParent);
            return 3;
        }

        var info = new JOBOBJECT_EXTENDED_LIMIT_INFORMATION();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if (!SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, ref info, (uint)Marshal.SizeOf(typeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION))))
        {
            Console.Error.WriteLine("SetInformationJobObject failed: " + Marshal.GetLastWin32Error());
            CloseHandle(hJob);
            if (hParent != IntPtr.Zero) CloseHandle(hParent);
            return 4;
        }

        string exe = args[cmdStart];
        var cmdLine = new StringBuilder(QuoteArg(exe));
        for (int i = cmdStart + 1; i < args.Length; i++)
        {
            cmdLine.Append(' ').Append(QuoteArg(args[i]));
        }

        var si = new STARTUPINFO();
        si.cb = (uint)Marshal.SizeOf(typeof(STARTUPINFO));
        si.dwFlags = STARTF_USESTDHANDLES;
        si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
        si.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
        si.hStdError = GetStdHandle(STD_ERROR_HANDLE);

        PROCESS_INFORMATION pi;
        if (!CreateProcess(exe, cmdLine, IntPtr.Zero, IntPtr.Zero, true, CREATE_SUSPENDED | CREATE_NO_WINDOW, IntPtr.Zero, cwd, ref si, out pi))
        {
            Console.Error.WriteLine("CreateProcess failed: " + Marshal.GetLastWin32Error());
            CloseHandle(hJob);
            if (hParent != IntPtr.Zero) CloseHandle(hParent);
            return 5;
        }

        if (!AssignProcessToJobObject(hJob, pi.hProcess))
        {
            int err = Marshal.GetLastWin32Error();
            TerminateProcess(pi.hProcess, 1);
            CloseHandle(pi.hThread);
            CloseHandle(pi.hProcess);
            CloseHandle(hJob);
            if (hParent != IntPtr.Zero) CloseHandle(hParent);
            Console.Error.WriteLine("AssignProcessToJobObject failed: " + err);
            return 6;
        }

        ResumeThread(pi.hThread);
        CloseHandle(pi.hThread);

        IntPtr[] waitHandles = hParent != IntPtr.Zero ? new[] { pi.hProcess, hParent } : new[] { pi.hProcess };
        uint waitRes = WaitForMultipleObjects((uint)waitHandles.Length, waitHandles, false, INFINITE);

        int exitCode = 0;
        if (waitRes == 1 && hParent != IntPtr.Zero)
        {
            // Parent Electron exited (possibly crashed/killed). Give child brief grace then kill job tree.
            uint childWait = WaitForMultipleObjects(1, new[] { pi.hProcess }, false, 1500);
            if (childWait != 0)
            {
                TerminateJobObject(hJob, 1);
            }
            exitCode = 0;
        }
        else if (waitRes == 0)
        {
            uint childExitCode;
            if (GetExitCodeProcess(pi.hProcess, out childExitCode))
            {
                exitCode = unchecked((int)childExitCode);
            }
            else
            {
                Console.Error.WriteLine("GetExitCodeProcess failed: " + Marshal.GetLastWin32Error());
                exitCode = 1;
            }
        }
        else
        {
            Console.Error.WriteLine("WaitForMultipleObjects failed: " + Marshal.GetLastWin32Error());
            TerminateJobObject(hJob, 1);
            exitCode = 1;
        }

        CloseHandle(pi.hProcess);
        CloseHandle(hJob);
        if (hParent != IntPtr.Zero) CloseHandle(hParent);
        return exitCode;
    }
}
