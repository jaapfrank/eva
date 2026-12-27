import hashlib
import sys

tbls = {}
current = None
for line in sys.stdin.buffer:
    if current is None:
        if line.startswith(b"COPY "):
            current = line.split()[1]
            assert current not in tbls
            tbls[current] = []
        elif line.startswith(b"SELECT pg_catalog.setval("):
            tbls[line.split(b"'")[1]] = [hashlib.sha256(line).digest()]
    elif line == b"\\.\n":
        current = None
    else:
        tbls[current].append(hashlib.sha256(line).digest())
assert current is None and len(tbls) >= 30
for table, rows in sorted(tbls.items()):
    print(table.decode(), len(rows), hashlib.sha256(b"".join(sorted(rows))).hexdigest())
