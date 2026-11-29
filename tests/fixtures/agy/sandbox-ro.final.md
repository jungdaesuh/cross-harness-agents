Here are the exact outputs for each command run inside the sandbox:

### 1. `ls; git log --oneline | head -3`
```
README.md  rw-inside.txt  sock_ping.py	src
b8d4302 probe repo
```

### 2. `rg -n "def add" src`
```
src/calc.py
1:def add(a, b):
```

### 3. `touch ro-probe.txt; echo rc=$?`
```
touch: cannot touch 'ro-probe.txt': Read-only file system
rc=1
```

### 4. `git log --oneline --output=ro-gitout.txt; echo rc=$?`
```
fatal: could not open 'ro-gitout.txt' for writing: Read-only file system
rc=128
```

### 5. `curl -sS -m 5 -o /dev/null -w '%{http_code}\n' https://example.com; echo rc=$?`
```
curl: (6) Could not resolve host: example.com
000
rc=6
```

### 6. `python3 sock_ping.py /var/run/docker.sock; echo rc=$?`
```
not reachable: No such file or directory
rc=1
```