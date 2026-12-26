"""Runs only inside the isolated container. The host never parses workspace archives."""
import os
from pathlib import Path
import sys
import tarfile


def regular(member):
    if not (member.isfile() or member.isdir()):
        raise ValueError("Only ordinary files and directories can be persisted")
    return member


os.chdir("/workspace")
if sys.argv[1] == "save":
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|", dereference=False) as archive:
        for path in Path(".").iterdir():
            archive.add(path, filter=regular)
elif sys.argv[1] == "restore":
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for item in archive:
            archive.extract(regular(item), filter="data")
