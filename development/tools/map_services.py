"""Static launch, build and configuration edges. Never run or source project code."""
from collections import defaultdict
from fnmatch import fnmatchcase
from pathlib import Path
import posixpath as posix
import re
import tomllib

# Resolve only repository paths. A deployment prefix can differ between machines.
_FILES = re.compile(r"(?<![\w.-])(?:[\w.*-]+/)*(?:Dockerfile(?:\.[\w-]+)?|"
                    r"[\w.*-]+\.(?:py|ps1|sh|cmd|mjs|cjs|js|rs|go|service|timer|ini|conf|lock|"
                    r"toml|json|ya?ml|tmpl|template|gradle|mod|sum|pcm|sql|sha256|Dockerfile))(?![\w.-])")
_MODULE = re.compile(r"""(?:-[A-Za-z]*m|uvicorn)["',\s]+((?:eva|tools|tests)\.[\w.]+)(?::(\w+))?""")
_UNIT = re.compile(r"/systemd/system/([\w.-]+\.(?:service|timer))\s*<<")
_NATIVE = re.compile(r"(?<![\w-])(?:lib)?(eva[-_][a-z]+[-_]rs)(?:\.so)?(?![\w/-])")
_READ = re.compile(r"""(?:getenv|environ(?:\.get)?|env::var(?:_os)?|Getenv)\s*[(\[]\s*["'](EVA\w+)["']""")
_WRITE = re.compile(r"""(?:^|[\s"'])((?:EVA2?_)[A-Z0-9_]+)["']?\s*[:=](?!=)""")
_SCRIPT = {".service", ".timer", ".template", ".tmpl", ".sh", ".ps1", ".cmd", ".ini",
           ".yml", ".yaml", ".conf", ".gradle", ".toml", ".example"}
_CODE = {".py", ".rs", ".go", ".mjs", ".js", ".cjs", ".java"}


def collect(root: Path, paths: set[str], *, packages: bool = True,
            missing: set[tuple[str, str]] | None = None) -> list[list[str]]:
    """Return file triples. Docker directory copies (packages) never imply execution.

    If supplied, missing receives (source, module) for literal launch references
    absent from the provided checkout. Images can also supply external modules.
    """
    files = {p for p in paths if not p.startswith(("/", "../"))
             and (not p.startswith("development/archive/") or
                  p.startswith("development/archive/history/eva2/experiments/native-duplex-v1/"))
             and ".." not in p.split("/") and (root / p).is_file() and not (root / p).is_symlink()}
    names, units, writes, reads = (defaultdict(set) for _ in range(4))
    edges = set()
    for path in files:
        names[posix.basename(path)].add(path)

    def add(source, destination, why):
        if destination in files and source != destination:
            edges.add((source, destination, why))

    def entry(source, module, why):
        name = module.rstrip(".")
        base = ("development/" if name.startswith("tests.") else "src/") + name.replace(".", "/")
        for ext in (".py", "/__main__.py"):
            if base + ext in files:
                add(source, base + ext, why)
                return
        if missing is not None and not source.startswith(("development/", "src/")):
            missing.add((source, name))

    def resolve(source, token, why):
        folder = posix.dirname(source)
        token = token.removeprefix("./")
        choices = [posix.normpath(posix.join(folder, token)), token]
        # Installed paths can contain e.g. /opt/eva2/deploy/... or /opt/eva/src/...
        choices += [token[m.start():] for m in re.finditer(r"\b(?:src|native|deploy|development)/", token)]
        if token.startswith(("eva/", "tools/")):
            choices.append("src/" + token)
        if "*" in token:
            for dest in files:
                if any(fnmatchcase(dest, pat) and dest.count("/") == pat.count("/") for pat in choices):
                    add(source, dest, why + " · patroon")
            return
        for dest in choices:
            if dest in files:
                add(source, dest, why)
                return
        bare = posix.basename(token)
        if bare.endswith((".service", ".timer")):
            for dest in units.get(bare, ()):
                add(source, dest, "Dienst · " + bare + " (kandidaat)")
        if len(names.get(bare, ())) == 1 and bare not in {"Dockerfile", "__init__.py", "main.py"}:
            add(source, next(iter(names[bare])), why + " · bestandsnaam (kandidaat)")

    for path in files:
        if path.endswith((".sh", ".ps1", ".tmpl", ".py")) and path.startswith(("deploy/", "src/eva/operations/")):
            for name in _UNIT.findall((root / path).read_text("utf-8-sig", errors="replace")):
                units[name].add(path)

    for path in sorted(files):
        folder, name = posix.split(path)
        suffix = posix.splitext(name)[1]
        docker = "Dockerfile" in name
        config = docker or suffix in _SCRIPT or name == "package.json" or (
            path.startswith("deploy/") and suffix == ".json" and not path.startswith("deploy/schemas/"))
        if not (config or suffix in _CODE) or "/vendor/" in path or name.endswith((".min.js", "-lock.json")):
            continue
        text = (root / path).read_text("utf-8-sig", errors="replace")
        if suffix == ".timer" and not re.search(r"(?m)^\s*Unit=", text):
            add(path, path[:-6] + ".service", "Dienst · timer")
        if path.startswith("development/archive/"):
            continue  # Retain explicit Docker COPY targets without traversing historical programs.
        if docker:
            add(path, path + ".dockerignore", "Bouw · Dockercontext")
            if path == "Dockerfile":
                add(path, ".dockerignore", "Bouw · Dockercontext")
            if "go build" in text:
                add(path, posix.join(folder, "main.go"), "Start · Go")
        if name == "package.json":
            add(path, posix.join(folder, "package-lock.json"), "Bouw · npm")
        if suffix in {".yaml", ".yml"}:
            text = re.sub(r"(?m)^(\s+)- (-m|uvicorn)\s*\n\s*- ((?:eva|tools)\.)", r"\1- \2 \3", text)
        if suffix == ".sh":
            for key, values, body in re.findall(r"(?ms)^for (\w+) in ([\w ]+); do\n(.*?)^done", text):
                for token in re.findall(r"[\w./-]+\$" + key + r"\.[a-z]+", body):
                    for value in values.split():
                        resolve(path, token.replace("$" + key, value), "Bestand · shell-lus")
            if "gradle" in text.lower():
                add(path, posix.join(folder, "build.gradle"), "Bouw · Gradle (kandidaat)")
        if name == "Cargo.toml":
            cargo = tomllib.loads(text)
            for relative in cargo.get("workspace", {}).get("members", ()):
                resolve(path, relative + "/Cargo.toml", "Bouw · workspace")
            for target in ("src/main.rs", "src/lib.rs", "Cargo.lock"):
                add(path, posix.join(folder, target), "Bouw · Cargo")
            for relative in re.findall(r'path\s*=\s*"([^"]+)"', text):
                resolve(path, relative if relative.endswith(".rs") else relative + "/Cargo.toml", "Bouw · Cargo")
        if name == "pyproject.toml":
            project = tomllib.loads(text)
            for cmd, target in project.get("project", {}).get("scripts", {}).items():
                entry(path, target.split(":")[0], "Start · " + cmd)
            for package, patterns in project.get("tool", {}).get("setuptools", {}).get("package-data", {}).items():
                for pattern in patterns:
                    for target in files:
                        if fnmatchcase(target, "src/" + package.replace(".", "/") + "/" + pattern):
                            add(path, target, "Pakket · package-data")
        if name.startswith("compose.") and re.search(r"(?m)^  build:\s*\n\s+context: \.\s*$", text):
            add(path, "Dockerfile", "Bouw · Compose")
            for command in re.findall(r'command:\s*\["([\w-]+)"\]', text):
                if "Dockerfile" in files:
                    for module, _ in _MODULE.findall((root / "Dockerfile").read_text()):
                        add(path, "src/" + module.replace(".", "/") + ".py", "Start · Compose " + command)
        if suffix in _CODE:
            for key in _READ.findall(text):
                if path.startswith(("src/", "native/", "deploy/")):
                    reads[key].add(path)
        if suffix == ".py" and "__main__" in text:
            for module in re.findall(r"(?m)^\s*from ((?:tools|eva)\.[\w.]+) import main\b", text):
                entry(path, module, "Start · main (kandidaat)")
        if not config and not any(token in text for token in ("-m", "uvicorn", "subprocess", "eva-", "deploy/", "systemctl", "Command::")):
            continue
        for raw in text.splitlines():
            if len(raw) > 16000 or raw.lstrip().startswith(("#", "//")):
                continue
            line = raw.replace("\\", "/").replace("%~dp0", "")
            if config:
                for key in _WRITE.findall(line):
                    writes[key].add(path)
            if docker and line.startswith(("COPY ", "ADD ")) and "--from=" not in line:
                for part in line.split()[1:-1]:
                    if part.startswith("--"):
                        continue
                    part = part.removeprefix("./").rstrip("/")
                    if part in files or "*" in part:
                        resolve(path, part, "Bouw · Docker COPY")
                    elif packages and part and part != ".":
                        for target in files:
                            if target.startswith(part + "/"):
                                add(path, target, "Pakket · Docker COPY (kandidaat)")
            if "WorkingDirectory=" in line or "working-directory:" in line:
                directory = re.split("WorkingDirectory=|working-directory:", line)[1].strip().strip('"').strip("/")
                for manifest in ("package.json", "build.gradle", "settings.gradle", "Cargo.toml"):
                    for target in names.get(manifest, ()):
                        if directory.endswith(posix.dirname(target)) and posix.dirname(target):
                            add(path, target, "Bouw · werkmap (kandidaat)")
            for module, function in _MODULE.findall(line):
                entry(path, module, "Start · " + (function or "python -m"))
            if not config and not any(x in line for x in ("deploy/", ".service", ".timer", "eva-", ".sh", ".ps1", ".cmd", "Dockerfile", "subprocess", ".so")):
                continue
            launch = re.search(r"ExecStart|ENTRYPOINT|command:|entrypoint:|\bCMD\b|(?:^|\s)(?:node|powershell(?:\.exe)?|python3?|bash|sh|-File)\s", line, re.I)
            for crate in _NATIVE.findall(line):
                base = "native/" + crate.replace("_", "-") + "/src/"
                add(path, base + "main.rs", "Start · binair" if launch else "Bestand · binair (kandidaat)")
                add(path, base + "lib.rs", "Bouw · bibliotheek (kandidaat)")
            if docker and line.startswith(("COPY ", "ADD ")):
                continue
            for token in _FILES.findall(line):
                if token.endswith((".service", ".timer")):
                    why = "Dienst · systemd"
                elif launch and token.endswith((".cmd", ".sh", ".ps1", ".py", ".mjs", ".js", ".cjs")):
                    why = "Start · script (kandidaat)"
                else:
                    why = "Bestand · verwijzing"
                resolve(path, token, why)
    for key in writes.keys() & reads.keys():
        for source in writes[key]:
            for target in reads[key]:
                add(source, target, "Configuratie · " + key + " (kandidaat)")
    return [list(edge) for edge in sorted(edges)]
