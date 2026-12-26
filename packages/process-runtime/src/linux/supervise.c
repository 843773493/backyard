#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static int poll_descriptors(struct pollfd descriptors[2]);

static int prepare_supervisor(void)
{
    return prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0);
}

static int create_private_pipe(int descriptors[2])
{
    return pipe2(descriptors, O_CLOEXEC);
}

static int register_exit_monitor(pid_t root)
{
    return syscall(SYS_pidfd_open, root, 0);
}

static const int stable_owner_argument_count = 1;

static int open_stable_owner(char *arguments[])
{
    int descriptor = atoi(arguments[0]);
    if (descriptor < 3 || fcntl(descriptor, F_SETFD, FD_CLOEXEC) < 0) return -1;
    struct pollfd owner = { descriptor, POLLIN, 0 };
    int result = poll(&owner, 1, 0);
    if (result < 0) return -1;
    if (result) {
        errno = ESRCH;
        return -1;
    }
    return descriptor;
}

static int register_command_exit(pid_t root, int stable_owner)
{
    (void)stable_owner;
    return register_exit_monitor(root);
}

static bool await_control(int owner, int monitor, int stable_owner)
{
    struct pollfd events[] = { { owner, POLLIN, 0 }, { monitor, POLLIN, 0 }, { stable_owner, POLLIN, 0 } };
    int ready;
    do { ready = poll(events, 3, -1); } while (ready < 0 && errno == EINTR);
    return ready > 0 && !events[1].revents && !events[2].revents && owner >= 0;
}

static bool require_process_tree;
static bool drain_adopted_children(pid_t session);

static bool drain_group(pid_t root, bool signaled)
{
    if (!signaled) return false;
    if (require_process_tree) return drain_adopted_children(0);
    // 子收割器接收原组内的孤儿；这里只等待此组。
    pid_t waited;
    do {
        waited = waitpid(-root, NULL, 0);
    } while (waited > 0 || (waited < 0 && errno == EINTR));
    return errno == ECHILD;
}

static void suppress_supervisor_dump(void)
{
    prctl(PR_SET_DUMPABLE, 0, 0, 0, 0);
}

static const char adopted_children_path[] = "/proc/thread-self/children";

static int verify_pty_session(int slave)
{
    (void)slave;
    return access(adopted_children_path, R_OK);
}

static bool drain_adopted_children(pid_t session)
{
    struct timespec started, now;
    clock_gettime(CLOCK_MONOTONIC, &started);
    for (;;) {
        FILE *children = fopen(adopted_children_path, "r");
        if (!children) return false;
        bool pending = false, valid = true;
        int child;
        while (fscanf(children, "%d", &child) == 1) {
            // 只枚举本监督器收养的进程。直接子 PID 在 waitpid 前不会复用。
            if (session && getsid(child) != session) continue;
            pending = true;
            if (kill(child, SIGKILL) < 0 && errno != ESRCH) {
                valid = false;
                break;
            }
            pid_t waited;
            do { waited = waitpid(child, NULL, WNOHANG); } while (waited < 0 && errno == EINTR);
            if (waited < 0) {
                valid = false;
                break;
            }
            // 收割会改变 children 的枚举位置，下一轮重读。
            if (waited > 0) break;
        }
        valid = valid && !ferror(children);
        fclose(children);
        if (!valid) return false;
        if (!pending) {
            if (session) return true;
            // 收养可能与 children 快照交错，需由内核确认本监督器已无子进程。
            if (waitpid(-1, NULL, WNOHANG) < 0 && errno == ECHILD) return true;
        }
        clock_gettime(CLOCK_MONOTONIC, &now);
        if (now.tv_sec - started.tv_sec >= 3) return false;
        const struct timespec delay = { .tv_nsec = 1000000 };
        nanosleep(&delay, NULL);
    }
}

static bool drain_pty_session(void)
{
    return drain_adopted_children(getpid());
}

#include "../posix/supervise.h"
