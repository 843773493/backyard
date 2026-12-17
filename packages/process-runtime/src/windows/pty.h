struct pty_pipe {
    HANDLE input, output;
};

// 有些目标的 Windows SDK 没有声明 ConPTY。按实际系统能力加载其公开接口。
typedef HRESULT (WINAPI *create_console_fn)(COORD, HANDLE, HANDLE, DWORD, HANDLE *);
typedef HRESULT (WINAPI *resize_console_fn)(HANDLE, COORD);
typedef void (WINAPI *close_console_fn)(HANDLE);

#ifndef PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE
#define PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE ProcThreadAttributeValue(22, FALSE, TRUE, FALSE)
#endif

struct native_pty {
    HANDLE console;
    resize_console_fn resize;
    close_console_fn close;
    SRWLOCK lock;
    HANDLE console_input, console_output;
    HANDLE output_thread;
    struct pty_pipe input, output;
};

static DWORD WINAPI relay_pty_pipe(void *context)
{
    struct pty_pipe *pipe = context;
    char buffer[16384];
    DWORD size;
    BOOL forward = TRUE;
    while (ReadFile(pipe->input, buffer, sizeof(buffer), &size, NULL) && size) {
        for (DWORD offset = 0; forward && offset < size;) {
            DWORD written;
            forward = WriteFile(pipe->output, buffer + offset, size - offset, &written, NULL) && written;
            if (forward) offset += written;
        }
        // 即使上游关闭，仍排空 ConPTY 的末尾输出以便 ClosePseudoConsole 返回。
    }
    CloseHandle(pipe->output);
    return 0;
}

static DWORD open_native_pty(struct native_pty *pty, COORD size)
{
    HMODULE kernel = GetModuleHandleW(L"kernel32.dll");
    create_console_fn create = (create_console_fn)(void *)GetProcAddress(kernel, "CreatePseudoConsole");
    pty->resize = (resize_console_fn)(void *)GetProcAddress(kernel, "ResizePseudoConsole");
    pty->close = (close_console_fn)(void *)GetProcAddress(kernel, "ClosePseudoConsole");
    if (!create || !pty->resize || !pty->close) return ERROR_NOT_SUPPORTED;
    InitializeSRWLock(&pty->lock);
    pty->input.input = GetStdHandle(STD_INPUT_HANDLE);
    pty->output.output = GetStdHandle(STD_OUTPUT_HANDLE);
    if (!CreatePipe(&pty->console_input, &pty->input.output, NULL, 0)
        || !CreatePipe(&pty->output.input, &pty->console_output, NULL, 0)) return GetLastError();
    HRESULT result = create(size, pty->console_input, pty->console_output, 0, &pty->console);
    if (FAILED(result)) return HRESULT_FACILITY(result) == FACILITY_WIN32 ? HRESULT_CODE(result) : (DWORD)result;
    pty->output_thread = CreateThread(NULL, 0, relay_pty_pipe, &pty->output, 0, NULL);
    if (!pty->output_thread) return GetLastError();
    HANDLE input = CreateThread(NULL, 0, relay_pty_pipe, &pty->input, 0, NULL);
    if (!input) return GetLastError();
    CloseHandle(input);
    return ERROR_SUCCESS;
}

static BOOL resize_native_pty(struct native_pty *pty, COORD size)
{
    AcquireSRWLockExclusive(&pty->lock);
    BOOL resized = pty->console && SUCCEEDED(pty->resize(pty->console, size));
    ReleaseSRWLockExclusive(&pty->lock);
    return resized;
}

static BOOL close_native_pty(struct native_pty *pty)
{
    AcquireSRWLockExclusive(&pty->lock);
    HANDLE console = pty->console;
    pty->console = NULL;
    ReleaseSRWLockExclusive(&pty->lock);
    pty->close(console);
    return WaitForSingleObject(pty->output_thread, 10000) == WAIT_OBJECT_0;
}

static BOOL read_pty_size(HANDLE owner, COORD *size)
{
    unsigned char packet[4];
    DWORD offset = 0;
    while (offset < sizeof(packet)) {
        DWORD count;
        if (!ReadFile(owner, packet + offset, sizeof(packet) - offset, &count, NULL) || !count) return FALSE;
        offset += count;
    }
    size->X = (SHORT)(packet[0] | packet[1] << 8);
    size->Y = (SHORT)(packet[2] | packet[3] << 8);
    return size->X > 0 && size->Y > 0;
}
