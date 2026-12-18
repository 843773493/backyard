#define WIN32_LEAN_AND_MEAN
#define _UNICODE
#define COBJMACROS

#include <conio.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>
#include <windows.h>
#include <exdisp.h>
#include <shlobj.h>
#include <shldisp.h>
#include <shlguid.h>
#include <servprov.h>
#include <shellapi.h>
#include <aclapi.h>
#include <winternl.h>

// COM 的 IShellDispatch2 方法名不带 Win32 API 的 A/W 后缀。
#undef ShellExecute

#ifndef BOXTEAM_PRODUCT_NAME
#define BOXTEAM_PRODUCT_NAME L"BoxTeam"
#endif

static BOOL append_text(
    wchar_t *buffer,
    size_t capacity,
    size_t *length,
    const wchar_t *text
) {
    size_t text_length = wcslen(text);
    if (*length + text_length + 1 > capacity) {
        return FALSE;
    }
    wmemcpy(buffer + *length, text, text_length);
    *length += text_length;
    buffer[*length] = L'\0';
    return TRUE;
}

static BOOL append_repeated(
    wchar_t *buffer,
    size_t capacity,
    size_t *length,
    wchar_t character,
    size_t count
) {
    if (*length + count + 1 > capacity) {
        return FALSE;
    }
    for (size_t index = 0; index < count; index += 1) {
        buffer[*length] = character;
        *length += 1;
    }
    buffer[*length] = L'\0';
    return TRUE;
}

/* 按 Windows 命令行解析规则转义用户参数，避免参数中的空格或引号被截断。 */
static BOOL append_quoted_argument(
    wchar_t *buffer,
    size_t capacity,
    size_t *length,
    const wchar_t *argument
) {
    size_t backslashes = 0;
    if (!append_text(buffer, capacity, length, L"\"")) {
        return FALSE;
    }
    for (const wchar_t *cursor = argument;; cursor += 1) {
        if (*cursor == L'\\') {
            backslashes += 1;
            continue;
        }
        if (*cursor == L'\"') {
            if (!append_repeated(buffer, capacity, length, L'\\', backslashes * 2 + 1) ||
                !append_text(buffer, capacity, length, L"\"")) {
                return FALSE;
            }
            backslashes = 0;
            continue;
        }
        if (*cursor == L'\0') {
            if (!append_repeated(buffer, capacity, length, L'\\', backslashes * 2)) {
                return FALSE;
            }
            break;
        }
        if (!append_repeated(buffer, capacity, length, L'\\', backslashes) ||
            !append_repeated(buffer, capacity, length, *cursor, 1)) {
            return FALSE;
        }
        backslashes = 0;
    }
    return append_text(buffer, capacity, length, L"\"");
}

static BOOL join_path(
    wchar_t *output,
    size_t capacity,
    const wchar_t *directory,
    const wchar_t *relative_path
) {
    int written = _snwprintf_s(
        output,
        capacity,
        _TRUNCATE,
        L"%ls\\%ls",
        directory,
        relative_path
    );
    return written >= 0;
}

static void pause_after_error(void) {
    if (GetConsoleWindow() != NULL && _wgetenv(L"BOXTEAM_NO_PAUSE") == NULL) {
        fputws(L"Press Enter to exit...", stderr);
        fflush(stderr);
        _getwch();
        fputws(L"\n", stderr);
    }
}

static int fail_with_message(const wchar_t *message) {
    fwprintf(stderr, L"BoxTeam launcher failed: %ls\n", message);
    pause_after_error();
    return 1;
}

static int show_update_error(const wchar_t *message) {
    MessageBoxW(NULL, message, L"BoxTeam 更新失败", MB_OK | MB_ICONERROR | MB_SETFOREGROUND);
    return 1;
}

/* 安装器通过交互桌面的 Shell 启动应用，不继承安装器的管理员令牌。 */
static int launch_from_desktop_shell(const wchar_t *executable, const wchar_t *argument) {
    IShellWindows *windows = NULL;
    IDispatch *desktop = NULL, *background = NULL, *application = NULL;
    IServiceProvider *provider = NULL;
    IShellBrowser *browser = NULL;
    IShellView *view = NULL;
    IShellFolderViewDual *folder = NULL;
    IShellDispatch2 *shell = NULL;
    VARIANT location, empty, parameters;
    VariantInit(&location);
    VariantInit(&empty);
    VariantInit(&parameters);
    location.vt = VT_I4;
    location.lVal = CSIDL_DESKTOP;
    long window = 0;
    BSTR file = NULL;
    HRESULT status = CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
    if (FAILED(status)) return fail_with_message(L"cannot initialize the desktop Shell");
#define SHELL_CHECK(expression) do { status = (expression); if (FAILED(status)) goto done; } while (0)
    SHELL_CHECK(CoCreateInstance(&CLSID_ShellWindows, NULL, CLSCTX_LOCAL_SERVER,
        &IID_IShellWindows, (void **)&windows));
    SHELL_CHECK(IShellWindows_FindWindowSW(windows, &location, &empty, SWC_DESKTOP,
        &window, SWFO_NEEDDISPATCH, &desktop));
    if (desktop == NULL) { status = E_FAIL; goto done; }
    SHELL_CHECK(IDispatch_QueryInterface(desktop, &IID_IServiceProvider, (void **)&provider));
    SHELL_CHECK(IServiceProvider_QueryService(provider, &SID_STopLevelBrowser,
        &IID_IShellBrowser, (void **)&browser));
    SHELL_CHECK(IShellBrowser_QueryActiveShellView(browser, &view));
    SHELL_CHECK(IShellView_GetItemObject(view, SVGIO_BACKGROUND, &IID_IDispatch, (void **)&background));
    SHELL_CHECK(IDispatch_QueryInterface(background, &IID_IShellFolderViewDual, (void **)&folder));
    SHELL_CHECK(IShellFolderViewDual_get_Application(folder, &application));
    SHELL_CHECK(IDispatch_QueryInterface(application, &IID_IShellDispatch2, (void **)&shell));
    file = SysAllocString(executable);
    if (file == NULL) { status = E_OUTOFMEMORY; goto done; }
    parameters.vt = VT_BSTR;
    parameters.bstrVal = SysAllocString(argument);
    if (parameters.bstrVal == NULL) { status = E_OUTOFMEMORY; goto done; }
    SHELL_CHECK(IShellDispatch2_ShellExecute(shell, file, parameters, empty, empty, empty));
done:
    VariantClear(&parameters);
    SysFreeString(file);
    if (shell) IShellDispatch2_Release(shell);
    if (application) IDispatch_Release(application);
    if (folder) IShellFolderViewDual_Release(folder);
    if (background) IDispatch_Release(background);
    if (view) IShellView_Release(view);
    if (browser) IShellBrowser_Release(browser);
    if (provider) IServiceProvider_Release(provider);
    if (desktop) IDispatch_Release(desktop);
    if (windows) IShellWindows_Release(windows);
    CoUninitialize();
#undef SHELL_CHECK
    if (FAILED(status)) {
        wchar_t message[128];
        _snwprintf_s(message, _countof(message), _TRUNCATE,
            L"desktop Shell launch failed (HRESULT 0x%08lx)", (unsigned long)status);
        return fail_with_message(message);
    }
    return 0;
}

static BOOL same_user_installation(const wchar_t *root) {
    wchar_t path[32768];
    DWORD bytes = sizeof(path);
    /* x64 启动器默认读取安装器登记的 64 位注册表视图。 */
    return RegGetValueW(HKEY_CURRENT_USER, L"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\" BOXTEAM_PRODUCT_NAME,
        L"InstallLocation", RRF_RT_REG_SZ, NULL, path, &bytes) == ERROR_SUCCESS &&
        !_wcsicmp(root, path);
}

static int request_component_update(const wchar_t *executable, const wchar_t *descriptor, BOOL machine, BOOL when_idle) {
    if (machine && when_idle) return fail_with_message(L"system installations require explicit approval");
    wchar_t parameters[32768];
    wcscpy_s(parameters, _countof(parameters), machine ? L"--apply-component-update " : L"--apply-user-component-update ");
    size_t used = wcslen(parameters);
    if (!append_quoted_argument(parameters, _countof(parameters), &used, descriptor) ||
        (when_idle && !append_text(parameters, _countof(parameters), &used, L" --when-idle"))) {
        return fail_with_message(L"update plan path is too long");
    }
    SHELLEXECUTEINFOW request = {0};
    request.cbSize = sizeof(request);
    request.fMask = SEE_MASK_NOASYNC;
    request.lpVerb = machine ? L"runas" : L"open";
    request.lpFile = executable;
    request.lpParameters = parameters;
    request.nShow = SW_HIDE;
    if (ShellExecuteExW(&request)) return 0;
    const DWORD error = GetLastError();
    if (error == ERROR_CANCELLED) return ERROR_CANCELLED;
    return fail_with_message(L"cannot start the protected update executor");
}

static BOOL direct_program_path(const wchar_t *file) {
    wchar_t name[32768];
    if (wcslen(file) >= _countof(name)) return FALSE;
    wcscpy_s(name, _countof(name), file);
    /* 逐层拒绝重解析点；通过系统 Program Files 的正常 ACL 保护安装执行器。 */
    for (wchar_t *cursor = name + 3; ; ++cursor) {
        if (*cursor != L'\\' && *cursor != L'\0') continue;
        const wchar_t saved = *cursor;
        *cursor = L'\0';
        const DWORD attributes = GetFileAttributesW(name);
        *cursor = saved;
        if (attributes == INVALID_FILE_ATTRIBUTES || (attributes & FILE_ATTRIBUTE_REPARSE_POINT)) return FALSE;
        if (!saved) return TRUE;
    }
}

static BOOL protected_program_directory(wchar_t *root) {
    PACL acl = NULL;
    PSECURITY_DESCRIPTOR descriptor = NULL;
    if (GetNamedSecurityInfoW(root, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
        NULL, NULL, &acl, NULL, &descriptor) != ERROR_SUCCESS || !acl) {
        LocalFree(descriptor);
        return FALSE;
    }
    const WELL_KNOWN_SID_TYPE groups[] = { WinWorldSid, WinAuthenticatedUserSid, WinBuiltinUsersSid };
    BOOL protected = TRUE;
    for (size_t index = 0; index < _countof(groups); ++index) {
        BYTE sid[SECURITY_MAX_SID_SIZE];
        DWORD size = sizeof(sid);
        if (!CreateWellKnownSid(groups[index], NULL, sid, &size)) { protected = FALSE; break; }
        TRUSTEE_W trustee = {0};
        BuildTrusteeWithSidW(&trustee, sid);
        ACCESS_MASK mask = 0;
        if (GetEffectiveRightsFromAclW(acl, &trustee, &mask) != ERROR_SUCCESS ||
            (mask & (FILE_WRITE_DATA | FILE_APPEND_DATA | FILE_DELETE_CHILD | DELETE | WRITE_DAC | WRITE_OWNER))) {
            protected = FALSE;
            break;
        }
    }
    LocalFree(descriptor);
    return protected;
}

static int apply_component_update(const wchar_t *root, const wchar_t *descriptor, BOOL machine, BOOL when_idle) {
    wchar_t node[32768], script[32768], command[32768] = L"";
    if (machine) {
        PWSTR program_files = NULL;
        wchar_t expected[32768];
        if (FAILED(SHGetKnownFolderPath(&FOLDERID_ProgramFilesX64, 0, NULL, &program_files))) {
            return show_update_error(L"无法定位受保护的 Windows 程序目录。");
        }
        const BOOL located = join_path(expected, _countof(expected), program_files, BOXTEAM_PRODUCT_NAME);
        CoTaskMemFree(program_files);
        if (!located || _wcsicmp(root, expected) || !protected_program_directory(expected)) {
            return show_update_error(L"系统级在线更新需要安装在受保护的系统目录中。");
        }
    } else if (!same_user_installation(root)) {
        return show_update_error(L"更新程序与当前用户登记的 BoxTeam 安装位置不同。");
    }
    if (!join_path(node, _countof(node), root, L"runtime\\node\\node.exe") ||
        !join_path(script, _countof(script), root, L"launcher\\windows-apply-update.mjs") ||
        !direct_program_path(node) || !direct_program_path(script)) {
        return show_update_error(L"更新程序路径不存在或含有重解析点。");
    }
    wchar_t system_directory[MAX_PATH];
    if (!GetSystemDirectoryW(system_directory, _countof(system_directory))) return 1;
    PWSTR profile = NULL;
    if (FAILED(SHGetKnownFolderPath(&FOLDERID_Profile, 0, NULL, &profile))) return 1;
    const BOOL set_profile = SetEnvironmentVariableW(L"USERPROFILE", profile);
    CoTaskMemFree(profile);
    if (!set_profile) return 1;
    SetEnvironmentVariableW(L"PATH", system_directory);
    SetEnvironmentVariableW(L"NODE_OPTIONS", NULL);
    SetEnvironmentVariableW(L"NODE_PATH", NULL);
    SetEnvironmentVariableW(L"NODE_V8_COVERAGE", NULL);
    SetEnvironmentVariableW(L"NODE_COMPILE_CACHE", NULL);
    SetEnvironmentVariableW(L"NODE_DEBUG", NULL);
    SetEnvironmentVariableW(L"BOXTEAM_HOME", NULL);
    size_t used = 0;
    if (!append_quoted_argument(command, _countof(command), &used, node) ||
        !append_text(command, _countof(command), &used, L" ") ||
        !append_quoted_argument(command, _countof(command), &used, script) ||
        !append_text(command, _countof(command), &used, L" ") ||
        !append_quoted_argument(command, _countof(command), &used, descriptor) ||
        !append_text(command, _countof(command), &used, machine ? L" machine" : L" user") ||
        (when_idle && !append_text(command, _countof(command), &used, L" --when-idle"))) return 1;
    STARTUPINFOW startup = {.cb = sizeof(startup)};
    PROCESS_INFORMATION spawned;
    if (!CreateProcessW(node, command, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, root, &startup, &spawned)) {
        return show_update_error(L"无法启动更新签名与组件校验。");
    }
    CloseHandle(spawned.hThread);
    CloseHandle(spawned.hProcess);
    return 0;
}

static int watch_desktop_exit(const wchar_t *root) {
    typedef NTSTATUS (NTAPI *query_process_t)(HANDLE, PROCESSINFOCLASS, PVOID, ULONG, PULONG);
    query_process_t query_process = (query_process_t)GetProcAddress(
        GetModuleHandleW(L"ntdll.dll"), "NtQueryInformationProcess");
    PROCESS_BASIC_INFORMATION identity;
    if (!query_process ||
        query_process(GetCurrentProcess(), ProcessBasicInformation, &identity, sizeof(identity), NULL) < 0) return 1;

    HANDLE desktop = OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE,
        FALSE, (DWORD)identity.InheritedFromUniqueProcessId);
    if (!desktop) return GetLastError() == ERROR_INVALID_PARAMETER ? 0 : 1;

    wchar_t expected[32768], actual[32768];
    DWORD actual_length = _countof(actual);
    FILETIME desktop_start, watcher_start, exited, kernel, user;
    int result = 1;
    // 只接受启动本进程的本安装桌面。通过创建时间排除父 PID 已被重用。
    if (GetProcessTimes(desktop, &desktop_start, &exited, &kernel, &user) &&
        GetProcessTimes(GetCurrentProcess(), &watcher_start, &exited, &kernel, &user) &&
        CompareFileTime(&desktop_start, &watcher_start) < 0 &&
        join_path(expected, _countof(expected), root, L"runtime\\desktop\\boxteam.exe") &&
        QueryFullProcessImageNameW(desktop, 0, actual, &actual_length) && !_wcsicmp(actual, expected)) {
        DWORD stopped = WaitForSingleObject(desktop, 15000);
        if (stopped == WAIT_TIMEOUT) {
            // Electron 已完成应用退出，只有 Chromium 的原生清理仍可能阻塞。
            TerminateProcess(desktop, ERROR_TIMEOUT);
            stopped = WaitForSingleObject(desktop, 5000);
        }
        result = stopped == WAIT_OBJECT_0 ? 0 : 1;
    }
    CloseHandle(desktop);
    return result;
}

int wmain(int argument_count, wchar_t **arguments) {
    wchar_t module_path[32768];
    DWORD module_length = GetModuleFileNameW(NULL, module_path, _countof(module_path));
    if (module_length == 0 || module_length >= _countof(module_path)) {
        return fail_with_message(L"cannot resolve the launcher path");
    }
    if (argument_count == 4 && wcscmp(arguments[1], L"--installer-launch") == 0) {
        return launch_from_desktop_shell(arguments[2], arguments[3]);
    }
    if (argument_count == 3 && wcscmp(arguments[1], L"--update-error") == 0) {
        show_update_error(arguments[2]);
        return 0;
    }
    wchar_t *last_separator = wcsrchr(module_path, L'\\');
    if (last_separator == NULL) {
        return fail_with_message(L"cannot resolve the launcher directory");
    }
    wchar_t executable_name[256];
    wcsncpy_s(executable_name, _countof(executable_name), last_separator + 1, _TRUNCATE);
    const BOOL when_idle = argument_count == 4 && !wcscmp(arguments[3], L"--when-idle");
    if ((argument_count == 3 || when_idle) && !wcscmp(arguments[1], L"--request-component-update")) {
        wchar_t root[32768];
        wcscpy_s(root, _countof(root), module_path);
        root[last_separator - module_path] = L'\0';
        return request_component_update(module_path, arguments[2], !same_user_installation(root), when_idle);
    }
    *last_separator = L'\0';
    if (argument_count == 2 && !wcscmp(arguments[1], L"--watch-desktop-exit")) {
        return watch_desktop_exit(module_path);
    }
    if (argument_count == 3 && wcscmp(arguments[1], L"--apply-component-update") == 0) {
        return apply_component_update(module_path, arguments[2], TRUE, FALSE);
    }
    if ((argument_count == 3 || when_idle) && !wcscmp(arguments[1], L"--apply-user-component-update")) {
        return apply_component_update(module_path, arguments[2], FALSE, when_idle);
    }
    wchar_t manifest_path[32768];
    wchar_t node_path[32768];
    wchar_t launcher_path[32768];
    if (!join_path(manifest_path, _countof(manifest_path), module_path, L"runtime\\runtime-manifest.json") ||
        !join_path(node_path, _countof(node_path), module_path, L"runtime\\node\\node.exe") ||
        !join_path(launcher_path, _countof(launcher_path), module_path, L"launcher\\bin\\boxteam.mjs")) {
        return fail_with_message(L"the installed path is too long");
    }
    if (!SetEnvironmentVariableW(L"BOXTEAM_RUNTIME_MANIFEST", manifest_path)) {
        return fail_with_message(L"cannot set BOXTEAM_RUNTIME_MANIFEST");
    }
    if (!SetCurrentDirectoryW(module_path)) {
        return fail_with_message(L"cannot set the installed directory as the working directory");
    }

    wchar_t command_line[32768] = L"";
    size_t command_length = 0;
    if (!append_quoted_argument(command_line, _countof(command_line), &command_length, node_path) ||
        !append_text(command_line, _countof(command_line), &command_length, L" ") ||
        !append_quoted_argument(command_line, _countof(command_line), &command_length, launcher_path)) {
        return fail_with_message(L"the command line is too long");
    }
    if (wcsstr(executable_name, L"Doctor") != NULL &&
        !append_text(command_line, _countof(command_line), &command_length, L" doctor")) {
        return fail_with_message(L"the command line is too long");
    }
    for (int index = 1; index < argument_count; index += 1) {
        if (!append_text(command_line, _countof(command_line), &command_length, L" ") ||
            !append_quoted_argument(command_line, _countof(command_line), &command_length, arguments[index])) {
            return fail_with_message(L"the command line is too long");
        }
    }

    STARTUPINFOW startup_info;
    PROCESS_INFORMATION process_info;
    ZeroMemory(&startup_info, sizeof(startup_info));
    ZeroMemory(&process_info, sizeof(process_info));
    startup_info.cb = sizeof(startup_info);
    startup_info.dwFlags = STARTF_USESTDHANDLES;
    startup_info.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    startup_info.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    startup_info.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    if (!CreateProcessW(
        node_path,
        command_line,
        NULL,
        NULL,
        TRUE,
        CREATE_UNICODE_ENVIRONMENT,
        NULL,
        module_path,
        &startup_info,
        &process_info
    )) {
        wchar_t error_message[256];
        _snwprintf_s(
            error_message,
            _countof(error_message),
            _TRUNCATE,
            L"cannot start the bundled Node runtime (Windows error %lu)",
            GetLastError()
        );
        return fail_with_message(error_message);
    }

    CloseHandle(process_info.hThread);
    WaitForSingleObject(process_info.hProcess, INFINITE);
    DWORD exit_code = 1;
    GetExitCodeProcess(process_info.hProcess, &exit_code);
    CloseHandle(process_info.hProcess);
    if (exit_code != 0) {
        wchar_t error_message[256];
        _snwprintf_s(
            error_message,
            _countof(error_message),
            _TRUNCATE,
            L"BoxTeam exited with code %lu",
            exit_code
        );
        return fail_with_message(error_message);
    }
    return 0;
}
