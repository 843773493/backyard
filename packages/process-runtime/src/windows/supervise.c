#define _WIN32_WINNT 0x0A00
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <io.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#include "pty.h"

static HANDLE control_handle(const wchar_t *value)
{
    if (value[0] == L'h') return (HANDLE)(uintptr_t)_wcstoui64(value + 1, NULL, 10);
    return (HANDLE)_get_osfhandle(_wtoi(value));
}

static int reply(HANDLE receipt, const char *status, DWORD value)
{
    char message[48];
    int length = snprintf(message, sizeof(message), "%s %lu\n", status, (unsigned long)value);
    DWORD written = 0;
    return length > 0 && WriteFile(receipt, message, (DWORD)length, &written, NULL) && written == (DWORD)length;
}

static int fail(HANDLE receipt, DWORD error)
{
    reply(receipt, "error", error);
    return 125;
}

struct owner_watch_context {
    HANDLE owner;
    HANDLE completions;
    struct native_pty *pty;
};

enum { JOB_EVENTS = 1, ROOT_EXITED, OWNER_EXITED };

static DWORD WINAPI wait_owner(void *context)
{
    struct owner_watch_context *watch = context;
    char command;
    DWORD received;
    DWORD result = 0;
    // 终止与强制终止均释放整个 Job。调整尺寸使用同一条所有权管道。
    for (;;) {
        if (!ReadFile(watch->owner, &command, sizeof(command), &received, NULL) || !received) break;
        if (command == 'D') result = 1;
        if (command != 'R' || !watch->pty) break;
        COORD size;
        if (!read_pty_size(watch->owner, &size) || !resize_native_pty(watch->pty, size)) break;
    }
    if (watch->completions) PostQueuedCompletionStatus(watch->completions, 0, OWNER_EXITED, NULL);
    return result;
}

static VOID CALLBACK notify_root_exit(void *completions, BOOLEAN timed_out)
{
    (void)timed_out;
    PostQueuedCompletionStatus(completions, 0, ROOT_EXITED, NULL);
}

static int wait_limited_job(HANDLE completions, HANDLE root)
{
    HANDLE wait;
    if (!RegisterWaitForSingleObject(&wait, root, notify_root_exit, completions, INFINITE, WT_EXECUTEONLYONCE)) {
        return -1;
    }
    DWORD message;
    ULONG_PTR key;
    OVERLAPPED *payload;
    while (GetQueuedCompletionStatus(completions, &message, &key, &payload, INFINITE)) {
        if (key == JOB_EVENTS && message == JOB_OBJECT_MSG_JOB_MEMORY_LIMIT) return 1;
        if (key == ROOT_EXITED || key == OWNER_EXITED) return 0;
    }
    return -1;
}

static wchar_t *child_command_line(int command)
{
    // 转发绑定已编码的 Windows 命令行，保留实际命令参数的引号和反斜线。
    const wchar_t *tail = GetCommandLineW();
    for (int i = 0; i < command; i++) {
        while (*tail == L' ' || *tail == L'\t') tail++;
        BOOL quoted = FALSE;
        for (; *tail; tail++) {
            if (*tail == L'"') quoted = !quoted;
            else if (!quoted && (*tail == L' ' || *tail == L'\t')) break;
        }
    }
    while (*tail == L' ' || *tail == L'\t') tail++;
    return _wcsdup(tail);
}

int wmain(int argc, wchar_t *argv[])
{
    if (argc < 5) return 125;
    HANDLE owner = control_handle(argv[1]);
    HANDLE receipt = control_handle(argv[2]);
    if (owner == INVALID_HANDLE_VALUE || receipt == INVALID_HANDLE_VALUE || !owner || !receipt) return 125;
    int option = 3;
    HANDLE stable_owner = NULL;
    if (!wcscmp(argv[option], L"--stable-owner")) {
        if (argc < option + 4) return fail(receipt, ERROR_INVALID_PARAMETER);
        stable_owner = control_handle(argv[option + 1]);
        if (!stable_owner || stable_owner == INVALID_HANDLE_VALUE ||
            WaitForSingleObject(stable_owner, 0) != WAIT_TIMEOUT) return fail(receipt, ERROR_INVALID_HANDLE);
        option += 2;
        if (wcscmp(argv[option], L"--")) return fail(receipt, ERROR_INVALID_PARAMETER);
    }
    BOOL allow_breakaway = !wcscmp(argv[option], L"--allow-breakaway");
    if (allow_breakaway) ++option;
    if (!wcscmp(argv[option], L"--require-process-tree")) {
        if (allow_breakaway) return fail(receipt, ERROR_INVALID_PARAMETER);
        ++option;
    }
    if (option >= argc) return fail(receipt, ERROR_INVALID_PARAMETER);
    BOOL extra_pipes = !wcscmp(argv[option], L"--extra-pipes");
    if (extra_pipes && (++option >= argc || wcscmp(argv[option], L"--"))) {
        return fail(receipt, ERROR_INVALID_PARAMETER);
    }
    int command_index = option + 1;
    SIZE_T memory = 0;
    COORD dimensions = {0};
    if (!wcscmp(argv[option], L"--memory-limit-kb") && argc >= option + 4) {
        wchar_t *end;
        unsigned long long limit = _wcstoui64(argv[option + 1], &end, 10);
        if (*end || !limit || limit > SIZE_MAX / 1024) return fail(receipt, ERROR_INVALID_PARAMETER);
        memory = (SIZE_T)(limit * 1024);
        command_index += 2;
    } else if (!wcscmp(argv[option], L"--pty") && argc >= option + 5) {
        wchar_t *end;
        unsigned long cols = wcstoul(argv[option + 1], &end, 10);
        if (*end || !cols || cols > 32767) return fail(receipt, ERROR_INVALID_PARAMETER);
        unsigned long rows = wcstoul(argv[option + 2], &end, 10);
        if (*end || !rows || rows > 32767) return fail(receipt, ERROR_INVALID_PARAMETER);
        dimensions = (COORD){ (SHORT)cols, (SHORT)rows };
        command_index += 3;
    }
    if (argc <= command_index || wcscmp(argv[command_index - 1], L"--")) {
        return fail(receipt, ERROR_INVALID_PARAMETER);
    }

    HANDLE job = CreateJobObjectW(NULL, NULL);
    if (!job) return fail(receipt, GetLastError());
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION limits = {0};
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if (allow_breakaway) limits.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_BREAKAWAY_OK;
    if (memory) {
        limits.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_JOB_MEMORY;
        limits.JobMemoryLimit = memory;
    }
    if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, &limits, sizeof(limits))) {
        return fail(receipt, GetLastError());
    }
    HANDLE completions = NULL;
    if (memory) {
        completions = CreateIoCompletionPort(INVALID_HANDLE_VALUE, NULL, 0, 1);
        if (!completions) return fail(receipt, GetLastError());
        JOBOBJECT_ASSOCIATE_COMPLETION_PORT association = { (void *)JOB_EVENTS, completions };
        if (!SetInformationJobObject(job, JobObjectAssociateCompletionPortInformation,
                                     &association, sizeof(association))) return fail(receipt, GetLastError());
    }

    STARTUPINFOEXW startup = {0};
    startup.StartupInfo.cb = sizeof(startup);
    SIZE_T bytes = 0;
    InitializeProcThreadAttributeList(NULL, 2, 0, &bytes);
    startup.lpAttributeList = malloc(bytes);
    if (!startup.lpAttributeList) return fail(receipt, ERROR_NOT_ENOUGH_MEMORY);
    if (!InitializeProcThreadAttributeList(startup.lpAttributeList, 2, 0, &bytes)
        || !UpdateProcThreadAttribute(startup.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_JOB_LIST,
                                      &job, sizeof(job), NULL, NULL)) {
        return fail(receipt, GetLastError());
    }
    HANDLE stdio[5];
    BYTE child_fds[sizeof(int) + 5 * (sizeof(BYTE) + sizeof(HANDLE))] = {0};
    struct native_pty pty = {0};
    if (dimensions.X) {
        DWORD error = open_native_pty(&pty, dimensions);
        if (error) return fail(receipt, error);
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
        if (!UpdateProcThreadAttribute(startup.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                                       pty.console, sizeof(pty.console), NULL, NULL)) {
            return fail(receipt, GetLastError());
        }
    } else {
        const DWORD stdio_ids[] = {STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE};
        HANDLE original[5];
        const int count = extra_pipes ? 5 : 3;
        HANDLE supervisor = GetCurrentProcess();
        for (int i = 0; i < count; i++) {
            HANDLE source = i < 3 ? GetStdHandle(stdio_ids[i]) : (HANDLE)_get_osfhandle(i);
            if (!source || source == INVALID_HANDLE_VALUE) {
                if (i >= 3) return fail(receipt, ERROR_INVALID_HANDLE);
                source = CreateFileW(L"NUL", i == 0 ? GENERIC_READ : GENERIC_WRITE,
                                     FILE_SHARE_READ | FILE_SHARE_WRITE, NULL, OPEN_EXISTING, 0, NULL);
            }
            if (!DuplicateHandle(supervisor, source, supervisor, &stdio[i], 0, TRUE, DUPLICATE_SAME_ACCESS)) {
                return fail(receipt, GetLastError());
            }
            original[i] = source;
        }
        CloseHandle(original[0]);
        if (original[1] != original[0]) CloseHandle(original[1]);
        if (original[2] != original[0] && original[2] != original[1]) CloseHandle(original[2]);
        if (extra_pipes) {
            // CRT 按描述符序号传递两条额外协议管道，布局与 Windows libuv 一致。
            memcpy(child_fds, &count, sizeof(count));
            for (int i = 0; i < count; i++) {
                DWORD type = GetFileType(stdio[i]);
                child_fds[sizeof(count) + i] = 0x01 | (type == FILE_TYPE_PIPE ? 0x08 : type == FILE_TYPE_CHAR ? 0x40 : 0);
            }
            memcpy(child_fds + sizeof(count) + count, stdio, count * sizeof(HANDLE));
            startup.StartupInfo.cbReserved2 = sizeof(child_fds);
            startup.StartupInfo.lpReserved2 = child_fds;
            _close(3);
            _close(4);
        }
        startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
        startup.StartupInfo.hStdInput = stdio[0];
        startup.StartupInfo.hStdOutput = stdio[1];
        startup.StartupInfo.hStdError = stdio[2];
        if (!UpdateProcThreadAttribute(startup.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                       stdio, count * sizeof(HANDLE), NULL, NULL)) return fail(receipt, GetLastError());
    }

    struct owner_watch_context watch = { owner, completions, dimensions.X ? &pty : NULL };
    HANDLE owner_watch = CreateThread(NULL, 0, wait_owner, &watch, 0, NULL);
    if (!owner_watch) return fail(receipt, GetLastError());
    if (WaitForSingleObject(owner_watch, 0) == WAIT_OBJECT_0) return fail(receipt, ERROR_CANCELLED);
    PROCESS_INFORMATION child;
    wchar_t *command = child_command_line(command_index);
    if (!command) return fail(receipt, ERROR_NOT_ENOUGH_MEMORY);
    DWORD flags = EXTENDED_STARTUPINFO_PRESENT | (pty.console ? 0 : CREATE_NO_WINDOW);
    if (!CreateProcessW(NULL, command, NULL, NULL, !pty.console, flags,
                        NULL, NULL, &startup.StartupInfo, &child)) {
        return fail(receipt, GetLastError());
    }
    free(command);
    DeleteProcThreadAttributeList(startup.lpAttributeList);
    free(startup.lpAttributeList);
    if (pty.console) {
        CloseHandle(pty.console_input);
        CloseHandle(pty.console_output);
    } else {
        for (int i = 0; i < (extra_pipes ? 5 : 3); i++) CloseHandle(stdio[i]);
    }
    CloseHandle(child.hThread);

    HANDLE events[] = {child.hProcess, owner_watch, stable_owner};
    int limited = 0;
    BOOL started = reply(receipt, "ok", child.dwProcessId);
    if (started) {
        if (completions) limited = wait_limited_job(completions, child.hProcess);
        else {
            DWORD ready = WaitForMultipleObjects(stable_owner ? 3 : 2, events, FALSE, INFINITE);
            if (stable_owner && ready == WAIT_OBJECT_0 + 1) {
                DWORD control_result;
                if (!GetExitCodeThread(owner_watch, &control_result)) ready = WAIT_FAILED;
                else if (control_result == 1) {
                    events[1] = stable_owner;
                    ready = WaitForMultipleObjects(2, events, FALSE, INFINITE);
                }
            }
            if (ready == WAIT_FAILED) limited = -1;
        }
    }
    if (!TerminateJobObject(job, 1) || limited < 0) return 125;
    if (WaitForSingleObject(child.hProcess, 10000) != WAIT_OBJECT_0) return 125;
    ULONGLONG deadline = GetTickCount64() + 10000;
    for (;;) {
        JOBOBJECT_BASIC_ACCOUNTING_INFORMATION counts;
        if (!QueryInformationJobObject(job, JobObjectBasicAccountingInformation, &counts, sizeof(counts), NULL)) return 125;
        if (!counts.ActiveProcesses) break;
        if (GetTickCount64() >= deadline) return 125;
        Sleep(10);
    }
    DWORD status;
    if (!GetExitCodeProcess(child.hProcess, &status)) return 125;
    if (pty.console && !close_native_pty(&pty)) return 125;
    if (started) {
        const char *closed = limited ? "closed memory\n" : "closed\n";
        DWORD written;
        WriteFile(receipt, closed, (DWORD)strlen(closed), &written, NULL);
    }
    return limited ? 137 : (int)status;
}
