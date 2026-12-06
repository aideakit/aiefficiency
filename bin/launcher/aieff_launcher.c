// Console trampoline: <name>.exe + <name>.launch (UTF-8, first line = command-line prefix).
// Runs "<prefix> <rest of OUR raw command line>" so no shell re-parses the arguments.
#include <windows.h>
#include <stdlib.h>

static const wchar_t *skip_argv0(const wchar_t *p) {
    if (*p == L'"') { p++; while (*p && *p != L'"') p++; if (*p) p++; }
    else { while (*p && *p != L' ' && *p != L'\t') p++; }
    return p;
}

static BOOL WINAPI ignore_ctrl(DWORD t) { (void)t; return TRUE; }

int wmain(void) {
    wchar_t exe[MAX_PATH * 2];
    DWORD n = GetModuleFileNameW(NULL, exe, MAX_PATH * 2);
    if (n == 0 || n >= MAX_PATH * 2) return 120;
    wchar_t *dot = wcsrchr(exe, L'.');
    if (!dot) return 120;
    wcscpy_s(dot, 8, L".launch");
    HANDLE f = CreateFileW(exe, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, 0, NULL);
    if (f == INVALID_HANDLE_VALUE) { WriteFile(GetStdHandle(STD_ERROR_HANDLE), "aieff launcher: missing .launch file\r\n", 38, &n, NULL); return 120; }
    char buf[8192];
    DWORD got = 0;
    ReadFile(f, buf, sizeof buf - 1, &got, NULL);
    CloseHandle(f);
    DWORD start = (got >= 3 && (unsigned char)buf[0] == 0xEF) ? 3 : 0, end = start;
    while (end < got && buf[end] != '\r' && buf[end] != '\n') end++;
    int plen = MultiByteToWideChar(CP_UTF8, 0, buf + start, (int)(end - start), NULL, 0);
    const wchar_t *rest = skip_argv0(GetCommandLineW());
    size_t rlen = wcslen(rest);
    wchar_t *cmd = (wchar_t *)malloc((plen + rlen + 2) * sizeof(wchar_t));
    if (!cmd || plen <= 0) return 120;
    MultiByteToWideChar(CP_UTF8, 0, buf + start, (int)(end - start), cmd, plen);
    wcscpy_s(cmd + plen, rlen + 1, rest);
    STARTUPINFOW si = { sizeof si };
    PROCESS_INFORMATION pi;
    SetConsoleCtrlHandler(ignore_ctrl, TRUE);
    if (!CreateProcessW(NULL, cmd, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi)) return 121;
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD code = 1;
    GetExitCodeProcess(pi.hProcess, &code);
    return (int)code;
}
