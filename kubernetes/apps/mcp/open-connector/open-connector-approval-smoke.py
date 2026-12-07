"""Boot an isolated candidate with disposable state and check its public health route."""
import subprocess
import sys
import time

image = sys.argv[1]
container = subprocess.check_output([
    "docker", "run", "--rm", "-d", "--network", "none", "--read-only", "--user", "1000:1000",
    "--tmpfs", "/app/data:uid=1000,gid=1000,mode=0700", "--tmpfs", "/tmp:mode=1777", image,
], text=True).strip()
try:
    for _ in range(30):
        check = subprocess.run([
            "docker", "exec", container, "node", "-e",
            "fetch('http://127.0.0.1:3000/health').then(response => process.exit(response.ok ? 0 : 1))",
        ], capture_output=True, timeout=5)
        if check.returncode == 0:
            print("Open Connector candidate health check passed.")
            break
        time.sleep(0.5)
    else:
        raise SystemExit("Open Connector candidate did not become healthy.")
finally:
    subprocess.run(["docker", "stop", container], stdout=subprocess.DEVNULL, check=False)
