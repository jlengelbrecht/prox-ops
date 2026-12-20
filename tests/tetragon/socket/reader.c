// Guest only. Bind every local endpoint ourselves before attempting a connection.
#include <arpa/inet.h>
#include <errno.h>
#include <grp.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

static const char *const paths[] = {
    "/run/containerd/containerd.sock",
    "/var/run/containerd/containerd.sock",
    "/run/containerd/containerd.sock.test",
    "/tmp/containerd.sock",
    "/run/containerd/other.sock"
};

struct endpoint {
    union {
        struct sockaddr_un local;
        struct sockaddr_in tcp;
    } addr;
    socklen_t len;
    int fd;
};

static int serve(struct endpoint *ep, const char *path) {
    int family = path ? AF_UNIX : AF_INET;
    ep->fd = socket(family, SOCK_STREAM, 0);
    if (ep->fd < 0)
        return 0;
    if (path) {
        struct sockaddr_un *u = &ep->addr.local;
        u->sun_family = AF_UNIX;
        if (strlen(path) >= sizeof(u->sun_path))
            return 0;
        memcpy(u->sun_path, path, strlen(path) + 1);
        ep->len = offsetof(struct sockaddr_un, sun_path) + strlen(path) + 1;
    } else {
        ep->addr.tcp.sin_family = AF_INET;
        ep->addr.tcp.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        ep->len = sizeof(ep->addr.tcp);
    }
    struct sockaddr *addr = (struct sockaddr *)&ep->addr;
    return bind(ep->fd, addr, ep->len) == 0 && listen(ep->fd, 8) == 0
        && getsockname(ep->fd, addr, &ep->len) == 0;
}

static int check(struct endpoint *ep, int deny) {
    struct sockaddr *addr = (struct sockaddr *)&ep->addr;
    int fd = socket(addr->sa_family, SOCK_STREAM, 0);
    if (fd < 0)
        return 0;
    int rc = connect(fd, addr, ep->len);
    int ok = deny ? (rc == -1 && errno == EACCES) : rc == 0;
    return close(fd) == 0 && ok;
}

int main(int argc, char **argv) {
    if (argc != 2 || getppid() != 1 || access("/krt05-vm", F_OK) != 0)
        return 1;
    int deny = !strcmp(argv[1], "deny");
    if (!deny && strcmp(argv[1], "allow"))
        return 2;
    enum { N = sizeof(paths) / sizeof(paths[0]) };
    struct endpoint endpoints[N + 1] = {0};
    umask(0);
    for (int i = 0; i <= N; ++i)
        if (!serve(&endpoints[i], i == N ? NULL : paths[i]))
            return 3;
    if (setgroups(0, NULL) || setgid(65534) || setuid(65534))
        return 4;
    // Check ordinary connections immediately after each targeted call.
    const int order[] = {0, N, 1, 2, 3, 4};
    _Static_assert(sizeof(order) / sizeof(order[0]) == N + 1, "check every endpoint");
    for (int i = 0; i <= N; ++i) {
        int idx = order[i];
        if (!check(&endpoints[idx], deny && idx < 2))
            return 5;
    }
    puts(deny ? "LAB two denied, four allowed" : "LAB six allowed");
    return 0;
}
