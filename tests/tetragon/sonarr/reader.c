// Run the same harmless BusyBox true executable under multiple paths in the VM.
#include <errno.h>
#include <grp.h>
#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

static int check(const char *path, int deny) {
    pid_t pid = fork();
    if (pid < 0)
        return 0;
    if (!pid) {
        char *argv[] = {"true", NULL};
        char *env[] = {NULL};
        char target[128];
        // Materialize the pathname in the child before entering the kernel.
        if (strlen(path) >= sizeof(target))
            _exit(44);
        memcpy(target, path, strlen(path) + 1);
        execve(target, argv, env);
        _exit(errno == EACCES ? 42 : 43);
    }
    int status;
    return waitpid(pid, &status, 0) == pid && WIFEXITED(status)
        && WEXITSTATUS(status) == (deny ? 42 : 0);
}

int main(int argc, char **argv) {
    if (argc != 2 || setgroups(0, NULL) || setgid(65534) || setuid(65534))
        return 1;
    // A literal may be unreadable by the entry probe. Measure it separately.
    if (!strcmp(argv[1], "literal")) {
        char *args[] = {"true", NULL};
        char *env[] = {NULL};
        execve("/tmp/xmrig", args, env);
        return errno == EACCES ? 42 : 43;
    }
    int deny = !strcmp(argv[1], "deny");
    if (!deny && strcmp(argv[1], "allow"))
        return 2;
    for (int i = 0; i < 3; ++i) {
        if (!check("/tmp/xmrig", deny) || !check("/tmp/xmrig-helper", 0)
                || !check("/tmp/notxmrig", 0) || !check("/bin/busybox", 0))
            return 3;
    }
    puts(deny ? "LAB denied" : "LAB allowed");
    return 0;
}
