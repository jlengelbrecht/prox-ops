// Disposable VM only. The same executable runs under two different paths.
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

static int receiver_offline(void) {
    struct sockaddr_in addr = {.sin_family = AF_INET, .sin_port = htons(8446),
                               .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
    int sock = socket(AF_INET, SOCK_STREAM, 0);
    if (sock < 0)
        return 0;
    int offline = connect(sock, (struct sockaddr *)&addr, sizeof(addr)) == -1
                  && errno == ECONNREFUSED;
    close(sock);
    return offline;
}

static int check(const char *path, int denied) {
    int fd = openat(AT_FDCWD, path, O_RDONLY);
    if (fd < 0)
        return denied && errno == EACCES;
    char buf[4];
    int ok = !denied && read(fd, buf, sizeof(buf)) == 3 && !memcmp(buf, "ok\n", 3);
    return close(fd) == 0 && ok;
}

int main(int argc, char **argv) {
    if (argc != 2 || setgroups(0, NULL) || setgid(65534) || setuid(65534))
        return 1;
    int deny = !strcmp(argv[1], "deny");
    if (!deny && strcmp(argv[1], "allow"))
        return 2;
    for (int i = 1; i <= 3; ++i) {
        if (!receiver_offline() || !check("/tmp/krt05-sentinel", deny)
            || !check("/tmp/krt05-control", 0) || !receiver_offline())
            return 3;
        if (deny)
            printf("LAB EACCES %d\n", i);
    }
    puts(deny ? "LAB denied" : "LAB allowed");
    return 0;
}
