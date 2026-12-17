# Runtime hook: runs before any app code when the frozen Windows exe starts.
# yank.spec builds with console=False (GUI subsystem), so Windows never creates
# a console, and a standard stream is None unless the launcher redirected it.
#
# - Redirected streams (`yank status > file`, the service log) are kept, but
#   switched to UTF-8: the frozen runtime ignores PYTHONIOENCODING, and the
#   locale codepage cannot encode most clipboard text and file names.
# - Missing streams go to the console of the terminal yank was typed into, or to
#   os.devnull when there is none (logon task), so that print() never fails.
import sys

if sys.platform == 'win32':
    import ctypes
    import os
    from ctypes import wintypes

    def _parent_pid(pid):
        kernel32 = ctypes.WinDLL('kernel32')
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        query = ctypes.WinDLL('ntdll').NtQueryInformationProcess
        query.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p
        ]
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return 0
        try:
            # PROCESS_BASIC_INFORMATION: six pointer-sized fields, parent PID last.
            info = (ctypes.c_size_t * 6)()
            failed = query(handle, 0, info, ctypes.sizeof(info), None)
            return 0 if failed else info[5]
        finally:
            kernel32.CloseHandle(handle)

    def _attach_terminal():
        # A onefile exe is two processes: the parent is the PyInstaller
        # bootloader, which has no console, and the terminal is one level above.
        pid = os.getpid()
        for _ in range(2):
            pid = _parent_pid(pid)
            if not pid:
                return False
            if ctypes.windll.kernel32.AttachConsole(wintypes.DWORD(pid)):
                return True
        return False

    _utf8 = {'encoding': 'utf-8', 'errors': 'replace'}

    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None:
            _stream.reconfigure(**_utf8)

    if None in (sys.stdin, sys.stdout, sys.stderr):
        _attached = _attach_terminal()
        _out = 'CONOUT$' if _attached else os.devnull
        _in = 'CONIN$' if _attached else os.devnull
        if sys.stdout is None:
            sys.stdout = open(_out, 'w', **_utf8)
        if sys.stderr is None:
            sys.stderr = open(_out, 'w', **_utf8)
        if sys.stdin is None:
            sys.stdin = open(_in, 'r', **_utf8)
