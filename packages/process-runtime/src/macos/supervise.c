#define _DARWIN_C_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <libproc.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdlib.h>
#include <sys/event.h>
#include <sys/proc.h>
#include <sys/proc_info.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static int prepare_supervisor(void)
{
    return 0;
}

static int create_private_pipe(int descriptors[2])
{
    if (pipe(descriptors) < 0) return -1;
    // 监督器是单线程，设置 CLOEXEC 后才 fork。
    return fcntl(descriptors[0], F_SETFD, FD_CLOEXEC) < 0
        || fcntl(descriptors[1], F_SETFD, FD_CLOEXEC) < 0 ? -1 : 0;
}

static int watch_exit(int monitor, pid_t pid)
{
    struct kevent event;
    EV_SET(&event, (uintptr_t)pid, EVFILT_PROC, EV_ADD | EV_ONESHOT, NOTE_EXIT, 0, NULL);
    return kevent(monitor, &event, 1, NULL, 0, NULL);
}

static int register_exit_monitor(pid_t root)
{
    int monitor = kqueue();
    if (monitor < 0) return -1;
    if (watch_exit(monitor, root) == 0) return monitor;
    int error = errno;
    close(monitor);
    errno = error;
    return -1;
}

static const int stable_owner_argument_count = 2;

static int open_stable_owner(char *arguments[])
{
    pid_t pid = atoi(arguments[0]);
    unsigned long long created = strtoull(arguments[1], NULL, 10);
    struct proc_bsdinfo identity;
    // 先登记事件，再核实出生时间。被替换的 PID 不能当成原 owner。
    int monitor = register_exit_monitor(pid);
    if (monitor < 0) return -1;
    if (fcntl(monitor, F_SETFD, FD_CLOEXEC) == 0 &&
        proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &identity, sizeof(identity)) == sizeof(identity) &&
        identity.pbi_start_tvsec * 1000000ULL + identity.pbi_start_tvusec == created &&
        identity.pbi_status != SZOMB) return monitor;
    close(monitor);
    errno = ESRCH;
    return -1;
}

static int register_command_exit(pid_t root, int stable_owner)
{
    if (stable_owner < 0) return register_exit_monitor(root);
    return watch_exit(stable_owner, root) < 0 ? -1 : stable_owner;
}

static bool await_control(int owner, int monitor, int stable_owner)
{
    (void)stable_owner;
    struct kevent watch, ready[3];
    if (owner >= 0) EV_SET(&watch, (uintptr_t)owner, EVFILT_READ, EV_ADD, 0, 0, NULL);
    int count;
    do {
        count = kevent(monitor, owner >= 0 ? &watch : NULL, owner >= 0, ready, 3, NULL);
    } while (count < 0 && errno == EINTR);
    for (int i = 0; i < count; i++) {
        if (ready[i].filter == EVFILT_PROC || (ready[i].flags & EV_ERROR)) return false;
    }
    return count > 0 && owner >= 0;
}

static bool drain_group(pid_t root, bool signaled)
{
    // macOS 将孤儿交给系统收割。最后一次信号已在 waitpid 前发送，此处只等待原组消失。
    // 只有僵尸进程的组也可能拒绝信号，组长被收割后用同一组的存在性确认。
    if (!signaled) return kill(-root, 0) < 0 && errno == ESRCH;
    uint64_t deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW) + 3000000000ULL;
    while (kill(-root, 0) == 0) {
        if (clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW) >= deadline) return false;
        const struct timespec delay = { .tv_nsec = 10000000 };
        nanosleep(&delay, NULL);
    }
    return errno == ESRCH;
}

static void suppress_supervisor_dump(void)
{
    // 复制真实命令的退出信号时，仅为监督器本身禁止 core dump。
    const struct rlimit limit = { 0, 0 };
    setrlimit(RLIMIT_CORE, &limit);
}

static dev_t pty_device;

static int verify_pty_session(int slave)
{
    struct stat info;
    if (fstat(slave, &info) < 0) return -1;
    pty_device = info.st_rdev;
    pid_t member;
    if (proc_listpids(PROC_TTY_ONLY, pty_device, &member, sizeof(member)) > 0 && member == getpid()) return 0;
    errno = ENOTSUP;
    return -1;
}

static bool drain_pty_session(void)
{
    const pid_t session = getpid();
    uint64_t deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW) + 3000000000ULL;
    int bytes = 64 * sizeof(pid_t);
    do {
        pid_t *members = malloc((size_t)bytes);
        if (!members) return false;
        int used = proc_listpids(PROC_TTY_ONLY, pty_device, members, bytes);
        if (used <= 0) {
            free(members);
            return false;
        }
        if (used == bytes) {
            free(members);
            if (bytes > 1024 * 1024) return false;
            bytes *= 2;
            continue;
        }
        bool pending = false;
        for (size_t i = 0; i < (size_t)used / sizeof(*members); ++i) {
            pid_t member = members[i];
            if (member <= 0 || member == session || getsid(member) != session) continue;
            struct proc_bsdinfo identity;
            if (proc_pidinfo(member, PROC_PIDTBSDINFO, 0, &identity, sizeof(identity)) <= 0) {
                if (errno == ESRCH) continue;
                free(members);
                return false;
            }
            if (identity.pbi_status == SZOMB || identity.e_tdev != (uint32_t)pty_device) continue;
            pending = true;
            if (kill(member, SIGKILL) < 0 && errno != ESRCH) {
                free(members);
                return false;
            }
        }
        free(members);
        if (!pending) return true;
        const struct timespec delay = { .tv_nsec = 1000000 };
        nanosleep(&delay, NULL);
    } while (clock_gettime_nsec_np(CLOCK_MONOTONIC_RAW) < deadline);
    return false;
}

#include "../posix/supervise.h"
