"""MCP tools for one non-root, offline container. No host paths or host credentials."""
from pathlib import Path
import os
import signal
import subprocess
import tempfile

from mcp.server.mcpserver import MCPServer

server = MCPServer("Eva task workspace", log_level="ERROR")
root = Path("/workspace")
jobs = {}


def local(path):
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("Choose a path under /workspace")
    return resolved


@server.tool(structured_output=False)
def write_file(path: str, content: str, mode: str = "rewrite") -> str:
    """Write UTF-8 text. Mode is rewrite or append. Creates parent directories."""
    file = local(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open({"rewrite": "w", "append": "a"}[mode], encoding="utf-8") as target:
        target.write(content)
    return f"Wrote {len(content.encode())} bytes to {file}"


@server.tool(structured_output=False)
def read_file(path: str, offset: int = 0, length: int = 16000) -> str:
    """Read UTF-8 text in characters. Offset starts at zero. Maximum 16,000 per call."""
    if offset < 0 or not 1 <= length <= 16000:
        raise ValueError("Invalid text bounds")
    with local(path).open(encoding="utf-8") as source:
        while offset:
            chunk = source.read(min(65536, offset))
            if not chunk:
                return ""
            offset -= len(chunk)
        return source.read(length)


@server.tool(structured_output=False)
def list_directory(path: str = "/workspace") -> str:
    """List the first 200 entries in a directory."""
    return "\n".join(sorted(entry.name for entry in local(path).iterdir())[:200])[:16000]


def result(pid, timeout_ms):
    process, output = jobs[pid]
    try:
        process.wait(timeout=min(30, max(timeout_ms, 0) / 1000))
    except subprocess.TimeoutExpired:
        return f"Running pid {pid}. Use read_process_output."
    # A background shell child must not outlive its foreground command.
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    with output:
        del jobs[pid]
        output.seek(0)
        data = output.read(16001)
    suffix = "\n[output truncated]" if len(data) > 16000 else ""
    return f"Exit code {process.returncode}\n" + data[:16000].decode(errors="replace") + suffix


@server.tool(structured_output=False)
def start_process(command: str, timeout_ms: int = 10000) -> str:
    """Run /bin/sh in /workspace with Python, Git, Node and offline Rust/Cargo (builds in /build). Wait at most 30 seconds."""
    if len(jobs) >= 4:
        raise ValueError("Collect earlier output before starting more processes")
    output = tempfile.TemporaryFile(dir="/tmp")
    process = subprocess.Popen(command, shell=True, cwd=root, stdin=subprocess.DEVNULL,
                               stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    jobs[process.pid] = process, output
    return result(process.pid, timeout_ms)


@server.tool(structured_output=False)
def read_process_output(pid: int, timeout_ms: int = 5000) -> str:
    """Collect exit code and up to 16,000 bytes of output from one started command."""
    return result(pid, timeout_ms)


@server.tool(structured_output=False)
def list_sessions() -> str:
    """List commands still running or with uncollected output."""
    return "No active sessions" if not jobs else "Pending: " + ", ".join(map(str, jobs))


if __name__ == "__main__":
    server.run()
