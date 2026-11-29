/* Minimal Win32 crash-monitor handshake stub for CrealityScan 4.3.4+.
 * Signals the named handshake event and waits for the parent process to exit. */
#define WIN32_LEAN_AND_MEAN
#include <stdlib.h>
#include <windows.h>
#include <shellapi.h>

int mainCRTStartup(void) {
  int argc = 0;
  LPWSTR *argv = CommandLineToArgvW(GetCommandLineW(), &argc);
  if (argv && argc >= 5 && !lstrcmpW(argv[1], L"--watch")) {
    DWORD pid = (DWORD)wcstoul(argv[2], NULL, 10);
    HANDLE ev = OpenEventW(EVENT_MODIFY_STATE, FALSE, argv[4]);
    if (ev) {
      SetEvent(ev);
      CloseHandle(ev);
    }
    if (pid) {
      HANDLE proc = OpenProcess(SYNCHRONIZE, FALSE, pid);
      if (proc) {
        WaitForSingleObject(proc, INFINITE);
        CloseHandle(proc);
      }
    }
  }
  if (argv) LocalFree(argv);
  ExitProcess(0);
}
