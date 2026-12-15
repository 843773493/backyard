#include <sys/ioctl.h>
#include <termios.h>

struct pty_buffer {
    char bytes[16384];
    size_t offset, end;
};

static void read_pty_bytes(struct pty_buffer *buffer, int fd, bool *ended, bool draining)
{
    ssize_t size = read_retry(fd, buffer->bytes, sizeof(buffer->bytes));
    if (size > 0) {
        buffer->offset = 0;
        buffer->end = (size_t)size;
    } else if (size == 0 || errno != EAGAIN || draining) {
        *ended = true;
    }
}

static bool write_pty_bytes(struct pty_buffer *buffer, int fd)
{
    ssize_t size = write(fd, buffer->bytes + buffer->offset, buffer->end - buffer->offset);
    if (size > 0) buffer->offset += (size_t)size;
    return size >= 0 || errno == EAGAIN || errno == EINTR;
}

static int pty_exit_signal_fd = -1;

static void wake_for_pty_exit(int signal)
{
    (void)signal;
    const int saved = errno;
    if (write(pty_exit_signal_fd, ".", 1) < 0) { /* 已有待处理的退出事件。 */ }
    errno = saved;
}

static int configure_pty(int slave, int resize, int owner, int root,
                         unsigned char packet[4], size_t *received)
{
    unsigned char command;
    ssize_t size = read_retry(owner, &command, 1);
    if (size != 1) return -1;
    if (resize) {
        packet[(*received)++] = command;
        if (*received == 4) {
            struct winsize dimensions = {
                .ws_col = (unsigned short)(packet[0] | packet[1] << 8),
                .ws_row = (unsigned short)(packet[2] | packet[3] << 8),
            };
            *received = 0;
            if (slave >= 0 && ioctl(slave, TIOCSWINSZ, &dimensions) < 0) return -1;
        }
    } else if (command == 'K') {
        return 1;
    } else if (command == 'T') {
        if (root > 0 && kill(root, SIGTERM) < 0 && errno != ESRCH) return -1;
    } else if (command != 'R') {
        return -1;
    } else {
        return 2;
    }
    return *received ? 2 : 0;
}

static bool close_pty_session(pid_t root, int *status, bool *root_exited)
{
    bool signaled = *root_exited || kill(root, SIGKILL) == 0 || errno == ESRCH;
    if (!*root_exited) {
        pid_t waited;
        do { waited = waitpid(root, status, 0); } while (waited < 0 && errno == EINTR);
        *root_exited = waited == root;
    }
    // 即使 shell 提前退出，监督器仍是终端的会话首进程，范围不会被复用。
    return *root_exited && drain_pty_session() && signaled;
}

static int relay_pty(int master, int slave, pid_t root, int owner, int receipt, int monitor)
{
    struct pty_buffer input = {0}, output = {0};
    bool input_ended = false, output_ended = false, root_exited = false, closing = false;
    unsigned char resize_packet[4];
    size_t resize_bytes = 0;
    bool resizing = false;
    int status;
    for (;;) {
        if (closing && !output_ended && output.offset == output.end) {
            read_pty_bytes(&output, master, &output_ended, true);
        }
        bool input_queued = input.offset < input.end;
        bool output_queued = output.offset < output.end;
        if (closing && output_ended && !output_queued) break;
        struct pollfd events[] = {
            { owner, POLLIN, 0 },
            { closing ? -1 : monitor, POLLIN, 0 },
            { input_ended || input_queued || closing || output_ended ? -1 : STDIN_FILENO, POLLIN, 0 },
            { output_queued ? STDOUT_FILENO : -1, POLLOUT, 0 },
            { closing || output_ended ? -1 : master, (short)((output_queued ? 0 : POLLIN)
                | (input_queued && !closing ? POLLOUT : 0)), 0 },
        };
        // 有待输出时等待消费端；否则 master 的 HUP 会造成空转。
        if (!events[4].events) events[4].fd = -1;
        int ready = poll(events, sizeof(events) / sizeof(events[0]), -1);
        if (ready < 0 && errno == EINTR) continue;
        if (ready < 0 || events[0].revents & (POLLHUP | POLLERR | POLLNVAL)) goto abandon;
        if (events[0].revents & POLLIN) {
            int action = configure_pty(closing ? -1 : slave, resizing, owner, closing ? 0 : root, resize_packet, &resize_bytes);
            if (action < 0) goto abandon;
            resizing = action == 2;
            if (action == 1 && !closing) {
                if (!close_pty_session(root, &status, &root_exited)) return 125;
                close(slave);
                closing = true;
            }
        }
        if (!closing && events[1].revents & POLLIN) {
            char wakeups[64];
            (void)read_retry(monitor, wakeups, sizeof(wakeups));
            pid_t exited;
            do { exited = waitpid(root, &status, WNOHANG); } while (exited < 0 && errno == EINTR);
            if (exited < 0) goto abandon;
            if (exited == root) {
                root_exited = true;
                if (!close_pty_session(root, &status, &root_exited)) return 125;
                close(slave);
                closing = true;
            }
        }
        if (!closing && events[2].revents) read_pty_bytes(&input, STDIN_FILENO, &input_ended, false);
        if (events[3].revents && !write_pty_bytes(&output, STDOUT_FILENO)) goto abandon;
        if (!closing && events[4].revents & POLLOUT && !write_pty_bytes(&input, master)) {
            input.offset = input.end;
            input_ended = true;
        }
        if (!closing && !output_queued && events[4].revents & (POLLIN | POLLHUP | POLLERR)) {
            read_pty_bytes(&output, master, &output_ended, false);
        }
    }
    close(master);
    close(STDOUT_FILENO);
    return report_status(status, receipt);

abandon:
    if (!closing && !close_pty_session(root, &status, &root_exited)) return 125;
    return report_status(status, receipt);
}

static int supervise_pty(int owner, int receipt, char *size[], char *command[])
{
    char *end;
    unsigned long cols = strtoul(size[0], &end, 10);
    if (*end || !cols || cols > 32767) return fail(receipt, EINVAL);
    unsigned long rows = strtoul(size[1], &end, 10);
    if (*end || !rows || rows > 32767) return fail(receipt, EINVAL);
    // 监督器保留会话首进程身份，shell 位于它自己的前台作业组。
    if (getsid(0) != getpid() && setsid() < 0) return fail(receipt, errno);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGHUP, SIG_IGN);
    signal(SIGTTOU, SIG_IGN);
    if (prepare_supervisor() < 0) return fail(receipt, errno);

    int master, slave, gate[2], startup[2], exited[2];
    struct winsize dimensions = { .ws_col = (unsigned short)cols, .ws_row = (unsigned short)rows };
    master = posix_openpt(O_RDWR | O_NOCTTY);
    if (master < 0 || grantpt(master) < 0 || unlockpt(master) < 0) return fail(receipt, errno);
    const char *slave_name = ptsname(master);
    if (!slave_name) return fail(receipt, errno);
    slave = open(slave_name, O_RDWR | O_NOCTTY);
    if (slave < 0 || ioctl(slave, TIOCSCTTY, 0) < 0 || ioctl(slave, TIOCSWINSZ, &dimensions) < 0
        || verify_pty_session(slave) < 0
        || create_private_pipe(gate) < 0 || create_private_pipe(startup) < 0
        || create_private_pipe(exited) < 0 || fcntl(exited[1], F_SETFL, O_NONBLOCK) < 0
        || fcntl(master, F_SETFL, O_NONBLOCK) < 0
        || fcntl(STDIN_FILENO, F_SETFL, O_NONBLOCK) < 0
        || fcntl(STDOUT_FILENO, F_SETFL, O_NONBLOCK) < 0) return fail(receipt, errno);
    pty_exit_signal_fd = exited[1];
    struct sigaction wake = { .sa_handler = wake_for_pty_exit, .sa_flags = SA_NOCLDSTOP };
    sigemptyset(&wake.sa_mask);
    if (sigaction(SIGCHLD, &wake, NULL) < 0) return fail(receipt, errno);

    pid_t root = fork();
    if (root < 0) return fail(receipt, errno);
    if (!root) {
        close(owner);
        close(receipt);
        close(master);
        close(gate[1]);
        close(startup[0]);
        close(exited[0]);
        close(exited[1]);
        int error;
        char allowed;
        if (read_retry(gate[0], &allowed, 1) != 1) {
            error = ECANCELED;
        } else if (dup2(slave, STDIN_FILENO) < 0 || dup2(slave, STDOUT_FILENO) < 0
                   || dup2(slave, STDERR_FILENO) < 0) {
            error = errno;
        } else {
            close(slave);
            close(gate[0]);
            signal(SIGCHLD, SIG_DFL);
            signal(SIGPIPE, SIG_DFL);
            signal(SIGHUP, SIG_DFL);
            signal(SIGTTOU, SIG_DFL);
            error = execute_command(command);
        }
        ssize_t reported = write(startup[1], &error, sizeof(error));
        (void)reported;
        _exit(126);
    }
    close(gate[0]);
    close(startup[1]);
    int error = 0;
    if (setpgid(root, root) < 0 || tcsetpgrp(slave, root) < 0 || write(gate[1], ".", 1) != 1) error = errno;
    close(gate[1]);
    if (!error) {
        struct pollfd events[] = { { owner, POLLIN, 0 }, { startup[0], POLLIN, 0 } };
        if (poll_descriptors(events) < 0 || events[0].revents) error = ECANCELED;
        else {
            ssize_t started = read_retry(startup[0], &error, sizeof(error));
            if (started != 0 && started != sizeof(error)) error = EIO;
        }
    }
    close(startup[0]);
    if (error || dprintf(receipt, "ok %ld\n", (long)root) < 0) {
        bool root_exited = false;
        int status;
        if (!close_pty_session(root, &status, &root_exited)) return 125;
        return error ? fail(receipt, error) : 125;
    }
    return relay_pty(master, slave, root, owner, receipt, exited[0]);
}
