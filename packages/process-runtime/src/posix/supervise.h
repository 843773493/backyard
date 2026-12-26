/* POSIX 共用启动门、所有权通道、回执及退出顺序。 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <paths.h>
#include <sys/resource.h>

static ssize_t read_retry(int fd, void *buffer, size_t size)
{
    ssize_t result;
    do {
        result = read(fd, buffer, size);
    } while (result < 0 && errno == EINTR);
    return result;
}

static int poll_descriptors(struct pollfd descriptors[2])
{
    int result;
    do {
        result = poll(descriptors, 2, -1);
    } while (result < 0 && errno == EINTR);
    return result;
}

static bool signal_group(pid_t root, int signal)
{
    // 组长即使已退出也未被 wait 回收，组号不能被下一次启动复用。
    return kill(-root, signal) == 0 || errno == ESRCH;
}

static int report_status(int status, int receipt)
{
    if (receipt >= 0) {
        dprintf(receipt, "closed\n");
        close(receipt);
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    // 让语言绑定保留信号退出，避免与程序主动返回同一数字混淆。
    int termination = WTERMSIG(status);
    sigset_t mask;
    sigemptyset(&mask);
    sigaddset(&mask, termination);
    suppress_supervisor_dump();
    signal(termination, SIG_DFL);
    sigprocmask(SIG_UNBLOCK, &mask, NULL);
    raise(termination);
    return 125;
}

static int finish(pid_t root, int receipt)
{
    int status;
    bool signaled = signal_group(root, SIGKILL);
    pid_t waited;
    do {
        waited = waitpid(root, &status, 0);
    } while (waited < 0 && errno == EINTR);
    if (waited != root || !drain_group(root, signaled)) return 125;
    return report_status(status, receipt);
}

static int execute_command(char *command[])
{
    if (strchr(command[0], '/')) {
        execv(command[0], command);
        return errno;
    }
    const char *path = getenv("PATH");
    if (!path) path = _PATH_DEFPATH;
    int missing = ENOENT;
    size_t name_length = strlen(command[0]) + 1;
    for (;;) {
        size_t length = strcspn(path, ":");
        size_t prefix = length ? length + 1 : 0;
        char *candidate = malloc(prefix + name_length);
        if (!candidate) return ENOMEM;
        memcpy(candidate, path, length);
        if (prefix) candidate[length] = '/';
        memcpy(candidate + prefix, command[0], name_length);
        // 每个候选都按原生程序执行，坏镜像直接返回 ENOEXEC。
        execv(candidate, command);
        int error = errno;
        free(candidate);
        if (error == EACCES) missing = EACCES;
        else if (error != ENOENT && error != ENOTDIR) return error;
        path += length;
        if (!*path) return missing;
        ++path;
    }
}

static void run_child(int gate, int startup, rlim_t memory, char *command[])
{
    char allowed;
    int error;
    if (setsid() < 0) {
        error = errno;
    } else {
        ssize_t released = read_retry(gate, &allowed, 1);
        if (released == 1) {
            close(gate);
            signal(SIGPIPE, SIG_DFL);
            const struct rlimit limit = { memory, memory };
            error = memory && setrlimit(RLIMIT_DATA, &limit) < 0 ? errno : execute_command(command);
        } else {
            error = released == 0 ? ECANCELED : errno;
        }
    }
    ssize_t reported = write(startup, &error, sizeof(error));
    (void)reported;
    _exit(126);
}

static int fail(int receipt, int error)
{
    dprintf(receipt, "error %d\n", error);
    return 125;
}

#include "pty.h"

int main(int argc, char *argv[])
{
    if (argc < 5) return 125;
    int owner = atoi(argv[1]);
    int receipt = atoi(argv[2]);
    if (owner < 3 || receipt < 3 || owner == receipt) return 125;
    int argument = 3;
    int stable_owner = -1;
    if (!strcmp(argv[argument], "--stable-owner")) {
        if (argc < argument + stable_owner_argument_count + 3) return fail(receipt, EINVAL);
        stable_owner = open_stable_owner(argv + argument + 1);
        if (stable_owner < 0) return fail(receipt, errno);
        argument += stable_owner_argument_count + 1;
        if (strcmp(argv[argument], "--")) return fail(receipt, EINVAL);
    }
    if (!strcmp(argv[argument], "--require-process-tree")) {
#ifdef __linux__
        if (access(adopted_children_path, R_OK) < 0) return fail(receipt, ENOTSUP);
        require_process_tree = true;
        if (++argument >= argc || strcmp(argv[argument], "--")) return fail(receipt, EINVAL);
#else
        return fail(receipt, ENOTSUP);
#endif
    }
    if (!strcmp(argv[argument], "--pty") && argc >= 8 && !strcmp(argv[6], "--")) {
        return supervise_pty(owner, receipt, argv + 4, argv + 7);
    }
    int command = argument + 1;
    rlim_t memory = 0;
    if (!strcmp(argv[argument], "--memory-limit-kb") && argc >= 7) {
        char *end;
        errno = 0;
        unsigned long long limit = strtoull(argv[4], &end, 10);
        if (errno || *end || !limit || limit > RLIM_INFINITY / 1024) return fail(receipt, EINVAL);
        memory = (rlim_t)(limit * 1024);
        command = 6;
    }
    bool extra_pipes = !strcmp(argv[argument], "--extra-pipes");
    if (extra_pipes) {
        if (owner != 5 || receipt != 6 || fcntl(3, F_GETFD) < 0 || fcntl(4, F_GETFD) < 0) {
            return fail(receipt, EINVAL);
        }
        ++command;
    }
    if (argc <= command || strcmp(argv[command - 1], "--")) return fail(receipt, EINVAL);
    signal(SIGCHLD, SIG_DFL);
    signal(SIGPIPE, SIG_IGN);
    if (prepare_supervisor() < 0) return fail(receipt, errno);

    int gate[2], startup[2];
    if (create_private_pipe(gate) < 0 || create_private_pipe(startup) < 0) return fail(receipt, errno);
    pid_t root = fork();
    if (root < 0) return fail(receipt, errno);
    if (root == 0) {
        close(owner);
        close(receipt);
        close(gate[1]);
        close(startup[0]);
        run_child(gate[0], startup[1], memory, argv + command);
    }
    close(gate[0]);
    close(startup[1]);
    // 监督器只保留所有权和退出通道，不占用实际命令的 I/O。
    close(STDIN_FILENO);
    close(STDOUT_FILENO);
    close(STDERR_FILENO);
    if (extra_pipes) {
        close(3);
        close(4);
    }
    int exited = register_command_exit(root, stable_owner);
    if (exited < 0) {
        int error = errno;
        close(gate[1]);
        finish(root, -1);
        return fail(receipt, error);
    }
    ssize_t allowed = write(gate[1], ".", 1);
    int gate_error = errno;
    close(gate[1]);
    if (allowed != 1) {
        finish(root, -1);
        return fail(receipt, gate_error);
    }

    struct pollfd events[] = { { owner, POLLIN, 0 }, { startup[0], POLLIN, 0 } };
    if (poll_descriptors(events) < 0 || events[0].revents) {
        // 主进程可能在 setsid 前退出。实际根仍是未回收的直接子进程。
        kill(root, SIGKILL);
        return finish(root, -1);
    }
    int error;
    ssize_t started = read_retry(startup[0], &error, sizeof(error));
    close(startup[0]);
    if (started != 0) {
        if (started != sizeof(error)) error = EIO;
        finish(root, -1);
        return fail(receipt, error);
    }
    if (dprintf(receipt, "ok %ld\n", (long)root) < 0) return finish(root, -1);
    while (await_control(owner, exited, stable_owner)) {
        char action;
        ssize_t size = read_retry(owner, &action, 1);
        if (size == 1 && action == 'D' && stable_owner >= 0) {
            close(owner);
            owner = -1;
            continue;
        }
        if (size != 1 || action == 'K') break;
        if (action != 'T' || !signal_group(root, SIGTERM)) break;
    }
    return finish(root, receipt);
}
