"""Test environments: Docker containers that run the generated policy (the Test Results & Logs tab).

Talks to the Docker Engine through the official SDK. Long operations stream their progress as
one JSON event per line on stdout (see `emit`); everything else answers with one JSON object.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Iterator

# The platforms CFEngine supports that run in a Linux container: the base image, the CFEngine
# package platform it takes (release data classexpr) and how packages install. RHEL-compatible
# ones use AlmaLinux (CentOS 7 for 7, the only free image of it).
PLATFORMS = {
    "ubuntu-20": {"label": "Ubuntu 20.04", "image": "ubuntu:20.04", "package": "ubuntu_20", "family": "deb"},
    "ubuntu-22": {"label": "Ubuntu 22.04", "image": "ubuntu:22.04", "package": "ubuntu_22", "family": "deb"},
    "ubuntu-24": {"label": "Ubuntu 24.04", "image": "ubuntu:24.04", "package": "ubuntu_24", "family": "deb"},
    "debian-12": {"label": "Debian 12", "image": "debian:12", "package": "debian_12", "family": "deb"},
    "debian-13": {"label": "Debian 13", "image": "debian:13", "package": "debian_13", "family": "deb"},
    "rhel-7": {"label": "RHEL 7 (CentOS 7)", "image": "centos:7", "package": "redhat_7", "family": "yum"},
    "rhel-8": {"label": "RHEL 8 (AlmaLinux 8)", "image": "almalinux:8", "package": "redhat_8", "family": "rpm"},
    "rhel-9": {"label": "RHEL 9 (AlmaLinux 9)", "image": "almalinux:9", "package": "redhat_9", "family": "rpm"},
    "rhel-10": {"label": "RHEL 10 (AlmaLinux 10)", "image": "almalinux:10", "package": "redhat_10", "family": "rpm"},
}
# Release data arch -> Docker platform / image architecture.
DOCKER_PLATFORM = {"x86_64": "linux/amd64", "aarch64": "linux/arm64"}
DOCKER_ARCH = {"x86_64": "amd64", "aarch64": "arm64"}
# How CFEngine and what it needs get installed, by package family: (prerequisites, install {file}).
INSTALL = {
    "deb": (
        "DEBIAN_FRONTEND=noninteractive apt-get update -qq && "
        "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 procps curl ca-certificates",
        "DEBIAN_FRONTEND=noninteractive apt-get install -y {file}",
    ),
    "rpm": ("dnf install -y -q python3 procps-ng ca-certificates findutils", "dnf install -y {file}"),
    # CentOS 7 is end of life: its mirrors are gone, the vault keeps the packages.
    "yum": (
        "sed -i -e 's/^mirrorlist/#mirrorlist/' -e 's|^#baseurl=http://mirror.centos.org|baseurl=http://vault.centos.org|' "
        "/etc/yum.repos.d/CentOS-*.repo && yum install -y -q procps-ng curl ca-certificates",
        "yum install -y {file}",
    ),
}
RELEASES = "https://cfengine.com/release-data/{edition}/releases.json"
HTTP_TIMEOUT = 20
# Where fetched release data is kept, so a slow or missing network falls back to the last copy
# (set from the request's cacheDir, which main adds).
CACHE_DIR: str | None = None


class RunnerError(Exception):
    """A problem worth showing as is (the sidecar's one-line summary)."""


class ArchUnsupported(RunnerError):
    """Docker can't run containers of `arch` (an environment's "x86_64" / "aarch64"): the UI offers the other."""

    def __init__(self, message: str, arch: str):
        super().__init__(message)
        self.arch = arch


def emit(event: str, **fields) -> None:
    """One streamed event: a JSON object per line, flushed so main sees it at once."""
    try:
        print(json.dumps({"t": event, **fields}), flush=True)
    except BrokenPipeError:
        # Nobody's reading any more (the run was cancelled): stop without a traceback.
        os._exit(1)


# --- the Docker Engine ------------------------------------------------------


def _context_host(home: Path, environ: dict) -> str | None:
    """The endpoint of the current docker context (`docker context use`), unless it's "default"."""
    name = environ.get("DOCKER_CONTEXT")
    if not name:
        try:
            name = json.loads((home / ".docker" / "config.json").read_text()).get("currentContext")
        except (OSError, ValueError):
            return None
    if not name or name == "default":
        return None
    meta = home / ".docker" / "contexts" / "meta" / hashlib.sha256(name.encode()).hexdigest() / "meta.json"
    try:
        return json.loads(meta.read_text())["Endpoints"]["docker"]["Host"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def docker_host(home: Path | None = None, environ: dict | None = None) -> str | None:
    """Where the Docker Engine listens: DOCKER_HOST, the current context, or the first socket
    that exists. docker.from_env() only knows DOCKER_HOST and /var/run/docker.sock, which misses
    Docker Desktop (~/.docker/run), Colima and OrbStack."""
    home = home or Path.home()
    environ = os.environ if environ is None else environ
    if environ.get("DOCKER_HOST"):
        return environ["DOCKER_HOST"]
    context = _context_host(home, environ)
    if context:
        return context
    if sys.platform == "win32":
        return "npipe:////./pipe/docker_engine"
    for socket in (
        Path("/var/run/docker.sock"),
        home / ".docker/run/docker.sock",
        home / ".colima/default/docker.sock",
        home / ".orbstack/run/docker.sock",
        home / ".rd/docker.sock",
    ):
        if socket.exists():
            return f"unix://{socket}"
    return None


def client():
    import docker

    host = docker_host()
    if host is None:
        raise RunnerError("Docker isn't installed (no Docker Engine socket found)")
    return docker.DockerClient(base_url=host, timeout=30)


# Throwaway containers (image builds, checks) say which sidecar process they belong to.
LABEL_OWNER = "cfpb.owner"


def owner_labels() -> dict[str, str]:
    return {LABEL_OWNER: f"{socket.gethostname()}:{os.getpid()}"}


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_orphans(engine) -> None:
    """Removes the throwaway containers of sidecar runs that were killed before they could."""
    for container in engine.containers.list(all=True, filters={"label": LABEL_OWNER}):
        host, _, pid = container.labels.get(LABEL_OWNER, "").rpartition(":")
        ours = host == socket.gethostname() and LABEL_ENV not in container.labels
        if ours and pid.isdigit() and not _alive(int(pid)):
            container.remove(force=True)


def _docker_installed() -> bool:
    apps = [Path("/Applications/Docker.app"), Path("/Applications/OrbStack.app")]
    return bool(shutil.which("docker") or shutil.which("colima") or any(app.exists() for app in apps))


def doctor() -> dict:
    """Docker's state for the tab: available, or why not (not installed / not running)."""
    host = docker_host()
    if host is None:
        problem = "not_running" if _docker_installed() else "not_installed"
        message = "Start Docker, then retry." if problem == "not_running" else "Install Docker to run test hosts."
        return {"available": False, "problem": problem, "message": message, "host": None}
    try:
        engine = client()
        engine.ping()
        info = engine.info()
        version = engine.version().get("Version")
    except Exception as error:  # the SDK raises several types for a dead socket
        return {
            "available": False,
            "problem": "not_running",
            "message": f"Docker isn't responding: {error}",
            "host": host,
        }
    return {
        "available": True,
        "problem": None,
        "message": f"Docker {version} ({info.get('OperatingSystem')}, {info.get('Architecture')})",
        "host": host,
        "version": version,
        "arch": info.get("Architecture"),
    }


def images() -> dict:
    """Each platform's base image, and whether it's pulled already."""
    engine = client()
    present = {tag for image in engine.images.list() for tag in image.tags}
    return {
        "platforms": [
            {"id": key, "label": p["label"], "image": p["image"], "present": p["image"] in present}
            for key, p in PLATFORMS.items()
        ]
    }


# A Docker image reference: [registry[:port]/]name[:tag][@digest].
REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")


def split_reference(image: str) -> tuple[str, str]:
    """(repository, tag or digest) of an image reference; a registry's port isn't a tag."""
    if "@" in image:
        return tuple(image.split("@", 1))  # type: ignore[return-value]
    name, slash, last = image.rpartition("/")
    if ":" in last:
        last, tag = last.split(":", 1)
        return f"{name}{slash}{last}", tag
    return image, "latest"


def pull(image: str, arch: str | None = None) -> None:
    """Pulls an image (for `arch`, else the engine's own), streaming `progress` events (bytes over
    all layers) and `log` lines."""
    repository, tag = split_reference(image)
    layers: dict[str, tuple[int, int]] = {}
    last = -1
    platform = DOCKER_PLATFORM.get(arch) if arch else None
    for status in client().api.pull(repository, tag=tag, stream=True, decode=True, platform=platform):
        if "error" in status:
            raise RunnerError(status["error"])
        detail = status.get("progressDetail") or {}
        if status.get("id") and detail.get("total"):
            layers[status["id"]] = (detail.get("current", 0), detail["total"])
        elif status.get("id") and status.get("status") in ("Pull complete", "Already exists"):
            total = layers.get(status["id"], (0, 0))[1]
            layers[status["id"]] = (total, total)
        current, total = sum(c for c, _ in layers.values()), sum(t for _, t in layers.values())
        percent = int(current * 100 / total) if total else 0
        if percent != last:
            last = percent
            emit("progress", current=current, total=total)
        if not detail:
            emit("log", line=" ".join(str(status[k]) for k in ("id", "status") if status.get(k)))


# --- CFEngine packages ------------------------------------------------------


def _fetch_json(url: str):
    cached = Path(CACHE_DIR, "release-data", hashlib.sha256(url.encode()).hexdigest() + ".json") if CACHE_DIR else None
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as response:
            data = json.load(response)
    except (OSError, ValueError) as error:
        if cached and cached.is_file():
            return json.loads(cached.read_text())
        raise RunnerError(f"Couldn't read {url}: {error}") from error
    if cached:
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps(data))
    return data


def _matches(classexpr: str, platform: str, arch: str) -> bool:
    # e.g. "(redhat_9|centos_9).x86_64", "am_policy_hub.ubuntu_22.aarch64"
    expr = classexpr.removeprefix("!").removeprefix("am_policy_hub.")
    systems, _, expr_arch = expr.rpartition(".")
    return expr_arch == arch and platform in re.findall(r"[a-z]+_\d+", systems)


def _release(releases: dict, edition: str, version: str) -> dict:
    """The release data's entry for a version, or for "latest" the latest stable one."""
    entries = [r for r in releases.get("releases", []) if not r.get("debug")]
    if version == "latest":
        entry = next((r for r in entries if r.get("latest_stable")), None)
    else:
        entry = next((r for r in entries if r.get("version") == version), None)
    if entry is None:
        raise RunnerError(f"No CFEngine {edition} release {version}")
    return entry


def find_package(releases: dict, detail_of, edition: str, version: str, platform: str, arch: str, hub: bool) -> dict:
    """The package for a host, from CFEngine's release data (what cf-remote reads).
    `version`: an exact release, or "latest" for the latest stable one."""
    entry = _release(releases, edition, version)
    detail = detail_of(entry["URL"])
    for items in detail.get("artifacts", {}).values():
        for item in items:
            expr = item.get("classexpr", "")
            # Unpublished: built, but not supported (e.g. Ubuntu 20.04 hubs, Debian 11).
            if item.get("Published") is False:
                continue
            if edition == "enterprise" and expr.startswith("am_policy_hub.") != hub:
                continue
            if _matches(expr, platform, arch):
                return {
                    "url": item["URL"],
                    "sha256": item.get("SHA256"),
                    "version": entry["version"],
                    "filename": item["URL"].rsplit("/", 1)[1],
                }
    role = " hub" if edition == "enterprise" and hub else ""
    raise RunnerError(f"No CFEngine {edition}{role} {entry['version']} package for {platform} ({arch})")


def package(query: dict) -> dict:
    edition = query.get("edition", "community")
    if edition not in ("community", "enterprise"):
        raise RunnerError(f"Unknown edition: {edition}")
    platform = PLATFORMS.get(query.get("platform", ""), {}).get("package") or query.get("platform", "")
    releases = _fetch_json(RELEASES.format(edition=edition))
    return find_package(
        releases,
        _fetch_json,
        edition,
        query.get("version", "latest"),
        platform,
        query.get("arch", "x86_64"),
        bool(query.get("hub")),
    )


# --- environments -----------------------------------------------------------
#
# An environment (the tab's, saved in .policy-builder/test-environments.json):
#   {id, name, edition: "community"|"enterprise", version: "latest"|"3.27.1", hub: <host id>,
#    env: {KEY: value}, hosts: [{id, name, platform, ports: [{host, container}], env: {KEY: value}}]}
# Every container and the network carry labels (cfpb.env, cfpb.host), so state is found again
# from Docker itself after the app restarts.

LABEL_ENV, LABEL_HOST, LABEL_CONFIG = "cfpb.env", "cfpb.host", "cfpb.config"
# The architecture a container was asked for: Docker keeps no record of it.
LABEL_ARCH = "cfpb.arch"
CFENGINE = "/var/cfengine/bin"
# Agent runs per host and Deploy & run, until one repairs nothing (the environment's maxRuns, 1-10).
MAX_RUNS = 3
# promise_summary.log, one line per agent run (update.cf runs get their own). Community:
# "... Promises observed to be kept 97.44%, Promises repaired 2.56%, Promises not repaired 0.00%";
# Enterprise: "... Total promise compliance: 98% kept, 2% repaired, 1% not kept (out of 340 events) ...".
COMPLIANCE = (
    re.compile(r"kept ([\d.]+)%, Promises repaired ([\d.]+)%, Promises not repaired ([\d.]+)%"),
    re.compile(r"Total promise compliance: ([\d.]+)% kept, ([\d.]+)% repaired, ([\d.]+)% not kept"),
)


def _short(env_id: str) -> str:
    return re.sub(r"[^a-z0-9]", "", env_id.lower())[:8] or "env"


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "host"


def container_name(env: dict, host: dict) -> str:
    return f"cfpb-{_short(env['id'])}-{_slug(host['name'])}"


def network_name(env: dict) -> str:
    return f"cfpb-{_short(env['id'])}"


def host_env(env: dict, host: dict, dotenv: dict[str, str]) -> dict[str, str]:
    """Environment variables for a host: its own beat the environment's, which beat .env."""
    return {**dotenv, **(env.get("env") or {}), **(host.get("env") or {})}


def read_dotenv(path: str | None) -> dict[str, str]:
    """`KEY=value` lines (`#` comments, `export ` prefix and surrounding quotes allowed). A missing file is empty."""
    if not path or not os.path.isfile(path):
        return {}
    values = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


class _Lines:
    """Turns streamed output chunks into whole lines, emitted as `log` events."""

    def __init__(self, host: str | None, stream: str, keep: list[str] | None = None):
        self.host, self.stream, self.partial, self.keep = host, stream, "", keep

    def feed(self, chunk: bytes | str | None) -> None:
        if not chunk:
            return
        text = self.partial + (chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else chunk)
        *lines, self.partial = text.split("\n")
        for line in lines:
            self.line(line.rstrip("\r"))

    def line(self, line: str) -> None:
        emit("log", host=self.host, stream=self.stream, line=line)
        if self.keep is not None:
            self.keep.append(line)

    def close(self) -> None:
        if self.partial:
            self.line(self.partial)
            self.partial = ""


# A container's architecture as the environment's settings name it.
ARCH_LABELS = {"amd64": "x86-64", "arm64": "arm64"}


def _stopped(container) -> RunnerError:
    """Why a container stopped, from its last output: often an architecture this Docker can't run."""
    try:
        container.reload()
        output = container.logs(tail=5).decode("utf-8", "replace")
        docker_arch = container.labels.get(LABEL_ARCH)
    except Exception:  # removed meanwhile
        output, docker_arch = "", None
    if "exec format error" in output.lower():
        arch = next((name for name, value in DOCKER_ARCH.items() if value == docker_arch), None)
        if arch is None:
            return RunnerError("Docker can't run this architecture here: switch it in the environment's settings")
        label = ARCH_LABELS[docker_arch]
        other = next(value for value in ARCH_LABELS.values() if value != label)
        return ArchUnsupported(
            f"Docker can't run {label} containers here: switch the environment to {other}, "
            f"or turn on {label} emulation in Docker",
            arch,
        )
    last = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), None)
    return RunnerError(f"The container stopped: {last}" if last else "The container stopped")


def _exec_create(engine, container, command: list[str], **options) -> str:
    try:
        return engine.api.exec_create(container.id, command, **options)["Id"]
    except Exception as error:  # docker.errors.APIError; 409 when the container isn't running
        if getattr(error, "status_code", None) != 409:
            raise
        raise _stopped(container) from error


def run_in(
    engine, container, command: str, host: str | None, stream: str, environment: dict | None = None, keep=None
) -> int:
    """Runs a shell command in a container, streaming its output (also into `keep`); returns its exit code."""
    exec_id = _exec_create(engine, container, ["bash", "-lc", command], environment=environment or None)
    lines = _Lines(host, stream, keep)
    for out, err in engine.api.exec_start(exec_id, stream=True, demux=True):
        lines.feed(out)
        lines.feed(err)
    lines.close()
    return engine.api.exec_inspect(exec_id)["ExitCode"]


def _check(code: int, what: str) -> None:
    if code != 0:
        raise RunnerError(f"{what} failed (exit {code})")


def _has_image(engine, image: str, arch: str) -> bool:
    """Whether `image` is pulled for `arch` (a tag holds one architecture at a time)."""
    try:
        return engine.images.get(image).attrs.get("Architecture") == DOCKER_ARCH[arch]
    except Exception:  # docker.errors.ImageNotFound
        return False


def install_command(found: dict, install: str) -> str:
    """Downloads a package (from `package`), checks it against the release data's SHA-256, installs it."""
    sha256 = str(found.get("sha256") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise RunnerError(f"No checksum for {found['filename']} in CFEngine's release data")
    path = f"/tmp/{found['filename']}"
    file, check = shlex.quote(path), shlex.quote(f"{sha256}  {path}")
    download = f"curl -fsSL -o {file} {shlex.quote(found['url'])}"
    return f"{download} && echo {check} | sha256sum -c - && {install.format(file=file)} && rm {file}"


def ensure_image(
    engine,
    platform: str,
    edition: str,
    version: str,
    hub: bool,
    arch: str,
    host_id: str | None = None,
    base: str | None = None,
) -> str:
    """A local image with CFEngine installed (built once per platform, edition, role, version and arch).
    `base` is a custom image to build on instead of the platform's; `platform` then says which
    package it takes and how it installs."""
    if platform not in PLATFORMS:
        raise RunnerError(f"Unknown platform: {platform}")
    if base is not None and not REFERENCE.match(base):
        raise RunnerError(f"Not an image reference: {base}")
    role = "hub" if edition == "enterprise" and hub else "agent"
    spec = PLATFORMS[platform]
    image = base or spec["image"]
    found = package({"edition": edition, "version": version, "platform": platform, "arch": arch, "hub": hub})
    repository = f"cfpb-cache/{platform}"
    if base:
        repository = f"cfpb-cache/custom-{hashlib.sha256(base.encode()).hexdigest()[:12]}-{platform}"
    tag = f"{edition}-{role}-{found['version']}-{DOCKER_ARCH[arch]}"
    if _has_image(engine, f"{repository}:{tag}", arch):
        return f"{repository}:{tag}"
    label = f"{base or spec['label']} ({arch}) with CFEngine {edition} {found['version']} ({role})"
    emit("step", host=host_id, step="image", message=f"Preparing {label}")
    if not _has_image(engine, image, arch):
        pull(image, arch)
    # Custom images may set an entrypoint or a non-root user: the cached image drops both.
    builder = engine.containers.run(
        image,
        ["infinity"],
        entrypoint=["sleep"],
        user="root",
        detach=True,
        init=True,
        labels={"cfpb.build": "1", LABEL_ARCH: DOCKER_ARCH[arch], **owner_labels()},
        platform=DOCKER_PLATFORM[arch],
    )
    try:
        prerequisites, install = INSTALL[spec["family"]]
        _check(run_in(engine, builder, prerequisites, None, "setup"), "Installing prerequisites")
        _check(run_in(engine, builder, install_command(found, install), None, "setup"), "Installing CFEngine")
        # The image keeps the builder's labels: blank the owner, or its containers would be swept.
        changes = ['ENTRYPOINT [""]', 'CMD ["sleep", "infinity"]', "USER root", f"LABEL {LABEL_OWNER}="]
        builder.commit(repository=repository, tag=tag, changes=changes)
    finally:
        builder.remove(force=True)
    return f"{repository}:{tag}"


# os-release codenames of releases whose derivatives (Mint, Pop!_OS, …) name them.
CODENAMES = {
    "focal": "ubuntu-20",
    "jammy": "ubuntu-22",
    "noble": "ubuntu-24",
    "bookworm": "debian-12",
    "trixie": "debian-13",
}
RHEL_LIKE = {"rhel", "centos", "rocky", "almalinux", "ol", "redhat"}


def parse_os_release(text: str) -> dict[str, str]:
    fields = {}
    for line in text.splitlines():
        key, equals, value = line.partition("=")
        if equals:
            fields[key.strip()] = value.strip().strip("'\"")
    return fields


def platform_of(fields: dict[str, str]) -> str | None:
    """The PLATFORMS key whose package an OS takes, from its os-release; None if unsure."""
    ids = {fields.get("ID", "").lower(), *fields.get("ID_LIKE", "").lower().split()}
    major = fields.get("VERSION_ID", "").split(".")[0]
    found = None
    if fields.get("ID") in ("ubuntu", "debian"):
        found = f"{fields['ID']}-{major}"
    elif ids & RHEL_LIKE and major:
        found = f"rhel-{major}"
    else:
        found = CODENAMES.get(fields.get("UBUNTU_CODENAME") or fields.get("VERSION_CODENAME") or "")
    return found if found in PLATFORMS else None


def inspect(request: dict) -> None:
    """Pulls a custom image if needed and reads its /etc/os-release: emits `detected` with the
    OS and the platform whose package it takes (null when that has to be picked)."""
    image, arch = request.get("image"), request.get("arch") or "x86_64"
    if not isinstance(image, str) or not REFERENCE.match(image):
        raise RunnerError(f"Not an image reference: {image}")
    if arch not in DOCKER_PLATFORM:
        raise RunnerError(f"Unknown architecture: {arch}")
    engine = client()
    if not _has_image(engine, image, arch):
        emit("step", step="pull", message=f"Pulling {image}")
        pull(image, arch)
    output = engine.containers.run(
        image,
        ["/etc/os-release"],
        entrypoint=["cat"],
        user="root",
        remove=True,
        labels=owner_labels(),
        platform=DOCKER_PLATFORM[arch],
    )
    fields = parse_os_release(output.decode("utf-8", "replace"))
    emit(
        "detected",
        image=image,
        os=fields.get("PRETTY_NAME") or fields.get("NAME") or None,
        platform=platform_of(fields),
    )
    emit("done")


def search(query: dict) -> dict:
    """Images matching `term`: pulled ones, and Docker Hub's when `hub` (its error, if any, as `hubError`)."""
    term = str(query.get("term") or "").strip().lower()
    engine = client()
    local = sorted(
        {
            tag
            for image in engine.images.list()
            for tag in image.tags
            if not tag.startswith("cfpb-cache/") and term in tag.lower()
        }
    )
    result: dict = {"local": local[:50], "hub": [], "hubError": None}
    if query.get("hub") and term:
        try:
            found = engine.images.search(term, limit=25)
            result["hub"] = [
                {
                    "name": item.get("name"),
                    "description": item.get("description") or "",
                    "stars": item.get("star_count", 0),
                    "official": bool(item.get("is_official")),
                }
                for item in found
            ]
        except Exception as error:  # offline, rate limited
            result["hubError"] = f"Docker Hub search failed: {error}"
    return result


def platforms(query: dict) -> dict:
    """Every platform, and whether this edition + version has a client / hub package for `arch`."""
    edition, version = query.get("edition", "community"), query.get("version", "latest")
    arch = query.get("arch", "x86_64")
    releases = _fetch_json(RELEASES.format(edition=edition))
    cache: dict[str, dict] = {}

    def detail_of(url: str) -> dict:
        if url not in cache:
            cache[url] = _fetch_json(url)
        return cache[url]

    def has(platform: str, hub: bool) -> bool:
        try:
            find_package(releases, detail_of, edition, version, platform, arch, hub)
            return True
        except RunnerError:
            return False

    listed = [
        # In Community any host can serve policy; an Enterprise hub needs the hub package.
        {"id": key, "label": spec["label"], "client": has(spec["package"], False), "hub": has(spec["package"], True)}
        for key, spec in PLATFORMS.items()
    ]
    # "latest" installs this release, which may be newer than the latest masterfiles.
    latest = next((r["version"] for r in releases.get("releases", []) if r.get("latest_stable")), None)
    return {"platforms": listed, "latest": latest}


def _labelled(engine, env: dict) -> dict:
    """The environment's containers by host id."""
    found = engine.containers.list(all=True, filters={"label": f"{LABEL_ENV}={env['id']}"})
    return {container.labels.get(LABEL_HOST): container for container in found}


def _network(engine, env: dict):
    name = network_name(env)
    existing = engine.networks.list(names=[name])
    return existing[0] if existing else engine.networks.create(name, labels={LABEL_ENV: env["id"]})


# Published ports listen on this machine only: Docker's default (every interface) would open a
# test hub's Mission Portal and cf-serverd to the network.
PUBLISH_ADDRESS = "127.0.0.1"


def _config_hash(image: str, host: dict) -> str:
    """What a container is created with that can't change afterwards: image, name and ports."""
    ports = sorted((int(p["host"]), int(p["container"])) for p in host.get("ports") or [])
    return hashlib.sha256(json.dumps([image, host["name"], ports, PUBLISH_ADDRESS]).encode()).hexdigest()[:16]


def _ensure_container(engine, env: dict, host: dict, image: str):
    existing = _labelled(engine, env).get(host["id"])
    config = _config_hash(image, host)
    if existing is not None and existing.labels.get(LABEL_CONFIG) != config:
        emit("step", host=host["id"], step="recreate", message="Recreating (image, name or ports changed)")
        existing.remove(force=True)
        existing = None
    if existing is not None:
        if existing.status != "running":
            existing.start()
        return existing
    emit("step", host=host["id"], step="create", message=f"Creating {container_name(env, host)}")
    # No environment: .env values go with each command (run_in), not into `docker inspect`.
    return engine.containers.run(
        image,
        "sleep infinity",
        name=container_name(env, host),
        hostname=_slug(host["name"]),
        detach=True,
        init=True,  # reaps zombies (an Enterprise hub leaves defunct httpd / php-fpm otherwise)
        network=network_name(env),
        platform=DOCKER_PLATFORM.get(env.get("arch") or "x86_64"),
        ports={f"{int(p['container'])}/tcp": (PUBLISH_ADDRESS, int(p["host"])) for p in host.get("ports") or []},
        labels={
            LABEL_ENV: env["id"],
            LABEL_HOST: host["id"],
            LABEL_CONFIG: config,
            LABEL_ARCH: DOCKER_ARCH.get(env.get("arch") or "x86_64"),
        },
    )


def _ip(engine, container, env: dict) -> str:
    container.reload()
    return container.attrs["NetworkSettings"]["Networks"][network_name(env)]["IPAddress"]


class ValidationFailed(RunnerError):
    """cf-promises refused the policy on the hub: its output, to trace the errors to blocks."""

    def __init__(self, message: str, lines: list[str]):
        super().__init__(message)
        self.lines = lines


# cf-promises on the hub: "/var/cfengine/masterfiles/services/cfbs/site.cf:93:19: error: …"
VALIDATION_ERROR = re.compile(r"(?P<path>\S+?\.cf):(?P<line>\d+):\d+: error: (?P<message>.*)")
# Where cfbs puts the project's own files in the policy set.
DEPLOYED = "services/cfbs/"


def validation_problems(lines: list[str], project: dict) -> list[dict]:
    """The hub's validation errors, each traced to its block where it's in the project's policy."""
    from cfpb_compiler import compile_project

    source_map: dict = {}
    try:
        compile_project(project, source_map=source_map)
    except Exception:  # the build compiled it already; without a map the errors keep their place
        source_map = {}
    block_files = {
        item: file["id"]
        for file in project.get("files", [])
        for item in [b["instanceId"] for b in file.get("blocks", [])] + [g["id"] for g in file.get("groups", [])]
    }
    problems: dict[tuple, dict] = {}
    for raw in lines:
        found = VALIDATION_ERROR.search(raw.strip())
        if not found:
            continue
        deployed, line = found["path"], int(found["line"])
        path = "./" + deployed.split(DEPLOYED, 1)[1] if DEPLOYED in deployed else deployed
        block = _block_at(source_map.get(path, {}), line)
        key = (path, line, found["message"])
        if key not in problems:
            problems[key] = {
                "message": found["message"],
                "cause": [],
                "count": 1,
                "block": block,
                "fileId": block_files.get(block) if block else None,
                "bundle": None,
                "file": path,
                "line": line,
            }
    return list(problems.values())


def _deploy_checked(engine, hub, masterfiles: str, hub_host: dict, project: dict) -> None:
    """_deploy, with a policy the hub refuses reported as the hub's problems, traced to blocks."""
    try:
        _deploy(engine, hub, masterfiles, hub_host["id"])
    except ValidationFailed as failure:
        problems = validation_problems(failure.lines, project)
        emit("problems", host=hub_host["id"], problems=problems)
        emit("host", host=hub_host["id"], state="failed", converged=False)
        if problems:
            first = problems[0]
            where = f"{first['file']}:{first['line']}"
            raise RunnerError(f"The hub refused the policy: {first['message']} ({where})") from failure
        raise


def _deploy(engine, hub, masterfiles: str, host_id: str | None = None) -> None:
    """Replaces the hub's /var/cfengine/masterfiles with the built policy set, and tags it."""
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        archive.add(masterfiles, arcname="masterfiles")
    _check(run_in(engine, hub, "rm -rf /var/cfengine/masterfiles", None, "setup"), "Clearing masterfiles")
    if not hub.put_archive("/var/cfengine", buffer.getvalue()):
        raise RunnerError("Couldn't copy the policy to the hub")
    # Clients' update.cf (and a bootstrap) needs masterfiles/cf_promises_validated, which clearing
    # removed and only the hub's own run writes again: tag it now, which also validates the policy.
    output: list[str] = []
    tagged = run_in(engine, hub, f"{CFENGINE}/cf-promises -T /var/cfengine/masterfiles", host_id, "setup", keep=output)
    if tagged != 0:
        raise ValidationFailed(f"Validating the policy on the hub failed (exit {tagged})", output)


# What build_policy takes: an exact release or master (it names a cache folder).
MASTERFILES = re.compile(r"^(\d+\.\d+\.\d+(-\d+)?|master)$")


@contextlib.contextmanager
def _locked(path: str) -> Iterator[None]:
    """Holds an exclusive lock on the file `path` (across processes) for the block."""
    with open(path, "a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:  # LK_LOCK gives up after 10 s
                    continue
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            yield  # closing the file unlocks it


@contextlib.contextmanager
def built_policy(request: dict, built: str | None = None) -> Iterator[str]:
    """The project built as a policy set in a folder of this run's own (runs may overlap),
    removed afterwards; yields its out/masterfiles. `built`: one the caller built already."""
    if built:
        yield built
        return
    builds = os.path.join(request["cacheDir"], "build")
    os.makedirs(builds, exist_ok=True)
    work = tempfile.mkdtemp(dir=builds)
    try:
        yield build_policy(request["content"], request["masterfiles"], request["cacheDir"], work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def build_policy(content: dict, masterfiles: str, cache_dir: str, work: str) -> str:
    """Builds the project as a policy set (cfbs) in `work`; returns its out/masterfiles.
    One pristine `cfbs init` per masterfiles version is kept, so a rebuild needs no network."""
    import cfbs.main
    from cfbs.cfbs_config import CFBSConfig

    import cfpb_backend

    if not isinstance(masterfiles, str) or not MASTERFILES.fullmatch(masterfiles):
        raise RunnerError(f"Unsupported masterfiles version: {masterfiles}")
    base = os.path.join(cache_dir, "masterfiles", masterfiles)
    # It names a folder that gets deleted: it must stay in the cache.
    if os.path.dirname(os.path.realpath(base)) != os.path.realpath(os.path.join(cache_dir, "masterfiles")):
        raise RunnerError(f"Unsupported masterfiles version: {masterfiles}")
    if not os.path.isfile(os.path.join(base, "cfbs.json")):
        os.makedirs(os.path.dirname(base), exist_ok=True)
        with _locked(os.path.join(os.path.dirname(base), ".lock")):
            # Another run may have downloaded it while this one waited.
            if not os.path.isfile(os.path.join(base, "cfbs.json")):
                emit("step", step="build", message=f"Downloading masterfiles {masterfiles}")
                # cfbs writes cfbs.json before downloading: move it into place only once complete.
                scratch = tempfile.mkdtemp(prefix=".init-", dir=os.path.dirname(base))
                try:
                    cfpb_backend._run_cfbs_init(scratch, masterfiles)
                    shutil.rmtree(base, ignore_errors=True)
                    os.replace(scratch, base)
                finally:
                    shutil.rmtree(scratch, ignore_errors=True)
    shutil.copytree(base, work, dirs_exist_ok=True)
    # The project's CFEngine Build modules, before its own policy (as a saved project has them).
    modules = content.get("buildModules") or []
    if modules:
        emit(
            "step",
            step="build",
            message="Adding modules: " + ", ".join(m.get("name", "?") for m in modules if not m.get("addedBy")),
        )
        try:
            cfpb_backend.add_build_modules(work, modules)
        except cfpb_backend.InitFailed as error:
            raise RunnerError(str(error)) from error
    options = {"type": "policy-set", "name": "test", "description": "Test build", "git": False, "content": content}
    cfpb_backend._update_cfbs_json(work, options)
    emit("step", step="build", message="Building the policy set")
    CFBSConfig.instance = None
    with cfpb_backend._cfbs_session(work, ["build"]) as tee:
        code = cfbs.main.main()
    for line in "".join(tee.chunks).splitlines():
        emit("log", host=None, stream="setup", line=line)
    if code != 0:
        raise RunnerError(f"cfbs build failed (exit {code})")
    return os.path.join(work, "out", "masterfiles")


def _bootstrapped(engine, container) -> bool:
    return run_in(engine, container, "test -s /var/cfengine/policy_server.dat", None, "quiet") == 0


def up(request: dict, finish: bool = True, masterfiles_dir: str | None = None) -> None:
    """Start: build the policy, make sure every host's container exists and runs CFEngine, deploy
    the policy to the hub and bootstrap everyone to it (`masterfiles_dir`: a policy set built already).
    With `hosts`, only those (and the hub they bootstrap to) are set up."""
    env, engine = request["environment"], client()
    sweep_orphans(engine)
    every = env.get("hosts") or []
    hub_host = next((h for h in every if h["id"] == env.get("hub")), every[0] if every else None)
    if hub_host is None:
        raise RunnerError("The environment has no hosts")
    only = set(request.get("hosts") or [h["id"] for h in every])
    hosts = [h for h in every if h["id"] in only or h is hub_host]
    # x86-64 by default, also on Apple Silicon (emulated there): the widest set of packages.
    arch = env.get("arch") or "x86_64"
    edition, version = env.get("edition", "community"), env.get("version", "latest")
    with built_policy(request, masterfiles_dir) as masterfiles_dir:
        dotenv = read_dotenv(request.get("envFile"))
        _network(engine, env)
        existing, containers, stale = _labelled(engine, env), {}, set()
        order = sorted(hosts, key=lambda h: h is not hub_host)
        for host in order:
            emit("host", host=host["id"], state="provisioning")
            image = ensure_image(
                engine,
                host["platform"],
                edition,
                version,
                host is hub_host,
                arch,
                host["id"],
                host.get("image") or None,
            )
            container = _ensure_container(engine, env, host, image)
            containers[host["id"]] = container
            kept = host["id"] in existing and existing[host["id"]].id == container.id
            if host is hub_host and not kept:
                # A new hub has new keys: every client that knew the old one bootstraps again (the
                # hub comes first, so the loop goes on over those it adds).
                stale = {h["id"] for h in every if h is not hub_host and h["id"] in existing}
                order += [h for h in every if h["id"] in stale and h not in order]
            elif host["id"] in stale and kept:
                _forget_hub(engine, container, host["id"])
        hub = containers[hub_host["id"]]
        _deploy_checked(engine, hub, masterfiles_dir, hub_host, (request.get("content") or {}).get("project") or {})
        hub_ip = _ip(engine, hub, env)
        for host in order:
            container = containers[host["id"]]
            if not _bootstrapped(engine, container):
                emit("step", host=host["id"], step="bootstrap", message=f"Bootstrapping to {hub_ip}")
                environment = host_env(env, host, dotenv)
                _check(
                    # Without the run bootstrapping does on its own: the test's counted runs do that work,
                    # so what it repairs or fails shows in their results.
                    run_in(
                        engine,
                        container,
                        f"{CFENGINE}/cf-agent --bootstrap {hub_ip} --skip-bootstrap-policy-run",
                        host["id"],
                        "setup",
                        environment,
                    ),
                    "Bootstrap",
                )
            emit("host", host=host["id"], state="ready", container=container.name, ip=_ip(engine, container, env))
        if edition == "enterprise":
            _setup_code(engine, hub, hub_host)
        if finish:
            emit("done")


def _forget_hub(engine, container, host_id: str) -> None:
    """Drops what a client knows of its hub, so it bootstraps again."""
    emit("step", host=host_id, step="bootstrap", message="Forgetting the old hub")
    run_in(engine, container, "rm -f /var/cfengine/policy_server.dat /var/cfengine/ppkeys/root-*.pub", host_id, "setup")


def _setup_code(engine, hub, hub_host: dict) -> None:
    """A fresh Mission Portal first-login code (it expires after an hour)."""
    exec_id = _exec_create(engine, hub, [f"{CFENGINE}/cf-hub", "--new-setup-code"])
    output = engine.api.exec_start(exec_id).decode("utf-8", "replace")
    code = re.search(r"\b(\d{4,})\b", output)
    port = next((int(p["host"]) for p in hub_host.get("ports") or [] if int(p["container"]) == 443), None)
    emit(
        "hub",
        host=hub_host["id"],
        setup_code=code.group(1) if code else None,
        url=f"https://localhost:{port}/" if port else None,
    )


# cf-agent's own location for what it's reporting on, e.g.
# "info: Promise belongs to bundle 'x' in file '/var/cfengine/inputs/services/cfbs/security.cf' near line 74".
BELONGS = re.compile(r"Promise belongs to bundle '([^']+)' in file '([^']+)' near line (\d+)")
# A promise module's error names its place itself: "… (/var/cfengine/inputs/services/cfbs/site.cf:30)".
IN_FILE = re.compile(r"(/[^\s():']+\.cf):(\d+)")
# A parser's error: "/var/cfengine/inputs/services/cfbs/site.cf:30:3: error: Undefined promise type 'git'".
PARSE_ERROR = re.compile(r"^(/\S+\.cf):(\d+):\d+: error: (.*)$")
# Roll-ups of an error already reported on its own line.
ROLLUP = re.compile(r"Method '[^']+' failed in some repairs|Errors encountered when actuating|Not all promises")
INPUTS = "/var/cfengine/inputs/services/cfbs/"
# What a run changed, by the promiser its info line names: a command run, a file copied to (not
# from), else the first quoted name (Created file '/x', Updated file '/x' with content '...').
EXECUTED = re.compile(r"Executing '[^']*' \.\.\. '(.*)'$")
COPIED = re.compile(r"Copied file '.*' to '(.*?)(?:\.cfnew)?'")
QUOTED = re.compile(r"'([^']*)'")
# Info lines about a repair already counted, or about no change.
NOT_A_REPAIR = re.compile(r"^(Completed execution|Last \d+ quoted lines)")
# A failed command names only its promiser (expanded): no "belongs to" line.
COMMAND_FAILED = re.compile(r"related to promiser '(.*)' -- ")
# A package module's error names only the package, with no "belongs to" line either.
PACKAGE_FAILED = re.compile(r"Error (?:installing|removing|updating|upgrading) package '([^']+)'")
QUOTED_PROMISER = re.compile(r'\s+"((?:\\.|[^"\\])*)"(?:\s|$)')
VARIABLE = re.compile(r"[$@](?:\([^)]*\)|\{[^}]*\})")


def _where(file: str) -> str | None:
    """A deployed policy file's path in the project ("./security.cf"), if it's one of ours."""
    return "./" + file[len(INPUTS) :] if file.startswith(INPUTS) else None


def add_problems(problems: dict[tuple, dict], found: list[dict], run: int) -> None:
    """One run's problems into a test's, the same problem counted once with the runs it came up in."""
    for problem in found:
        key = (problem["block"], problem["file"], problem["line"], problem["message"])
        if key in problems:
            problems[key]["count"] += problem["count"]
            problems[key]["runs"].append(run)
        else:
            problems[key] = {**problem, "runs": [run]}


def _promiser_at(promiser: str, policies: dict[str, str]) -> tuple[str, int] | None:
    """Where the project's policy writes `promiser` (path, 1-based line); its variables match anything,
    so the promise with the most literal text wins ("/bin/echo x" over "$(vars.package)")."""
    best, literal = None, -1
    for path, policy in policies.items():
        if not path.endswith(".cf"):
            continue
        for number, line in enumerate(policy.splitlines(), 1):
            quoted = QUOTED_PROMISER.match(line)
            if not quoted:
                continue
            parts = VARIABLE.split(re.sub(r"\\(.)", r"\1", quoted.group(1)))
            if len("".join(parts)) > literal and re.fullmatch(".*".join(map(re.escape, parts)), promiser, re.S):
                best, literal = (path, number), len("".join(parts))
    return best


def find_repairs(lines: list[str], source_map: dict, policies: dict) -> set[str]:
    """The blocks a run repaired something with, from its info lines (reports count as kept)."""
    blocks = set()
    for raw in lines:
        line = raw.strip()
        if not line.startswith("info:"):
            continue
        text = line[len("info:") :].strip()
        if NOT_A_REPAIR.match(text):
            continue
        named = EXECUTED.search(text) or COPIED.search(text)
        candidates = [named[1]] if named else QUOTED.findall(text)[:1]
        for candidate in candidates:
            found = _promiser_at(candidate, policies)
            block = _block_at(source_map.get(found[0], {}), found[1]) if found else None
            if block:
                blocks.add(block)
                break
    return blocks


def periodic_blocks(project: dict, library=None) -> set[str]:
    """Blocks with How often: in a test run (locks ignored, a host without any) they run every time.
    A run_interval parameter left at its default (Run Command's daily) is in the block's descriptor."""
    from cfpb_compiler import Library, params_with_defaults

    library = library or Library.load()
    periodic = set()
    for file in project.get("files", []):
        for block in file.get("blocks", []):
            declared = library.descriptors.get(block.get("blockId"), {}).get("parameters", [])
            params = params_with_defaults(declared, block.get("params") or {})
            own = str(params.get("run_interval") or "").strip()
            if str(block.get("runInterval") or "").strip() or own:
                periodic.add(block["instanceId"])
    return periodic


def find_problems(lines: list[str], source_map: dict, block_files: dict, policies: dict | None = None) -> list[dict]:
    """The errors of one agent run, each with what caused it (the info lines just before) and the
    block it comes from (cf-agent's file and line, through the compiler's source map; a failed
    command by its promiser in the project's `policies`)."""
    problems: dict[tuple, dict] = {}
    context: list[str] = []
    location: tuple[str, str, int] | None = None
    for raw in lines:
        line = raw.strip()
        parsed = PARSE_ERROR.match(line)
        if parsed:
            line = f"error: {parsed.group(3)} ({parsed.group(1)}:{parsed.group(2)})"
        belongs = BELONGS.search(line)
        if belongs:
            location = (belongs.group(1), belongs.group(2), int(belongs.group(3)))
            continue
        if line.startswith("info:"):
            context.append(line[len("info:") :].strip())
            context = context[-4:]
            continue
        if not line.startswith("error:"):
            continue
        message = line[len("error:") :].strip()
        if ROLLUP.search(message) and problems:
            continue
        # Its own place: the info lines before it are another promise's.
        named = IN_FILE.search(message) if not location else None
        if named:
            location, context = (None, named.group(1), int(named.group(2))), []
        command = COMMAND_FAILED.search(message) if not location and policies else None
        found = _promiser_at(command.group(1), policies) if command else None
        package = PACKAGE_FAILED.search(message) if not location and not found and policies else None
        if package:
            found = _promiser_at(package.group(1), policies)
            # The info lines before it are other promises': they didn't cause it.
            context = [] if found else context
        if found:
            location = (None, found[0], found[1])
        path = (found[0] if found else _where(location[1])) if location else None
        block = _block_at(source_map.get(path or "", {}), location[2]) if path and location else None
        key = (block or (location and location[1:]) or None, message)
        if key in problems:
            problems[key]["count"] += 1
        else:
            problems[key] = {
                "message": message,
                "cause": list(dict.fromkeys(c for c in context if c != message)),
                "count": 1,
                "block": block,
                "fileId": block_files.get(block) if block else None,
                "bundle": location[0] if location else None,
                "file": path or (location[1] if location else None),
                "line": location[2] if location else None,
            }
        context, location = [], None
    return list(problems.values())


def _block_at(ranges_by_block: dict, line: int) -> str | None:
    """The block (or group) whose lines hold `line`: the narrowest range wins."""
    best, size = None, None
    for block, ranges in ranges_by_block.items():
        for first, last in ranges:
            if first <= line <= last and (size is None or last - first < size):
                best, size = block, last - first
    return best


def _compliance(engine, container) -> dict | None:
    command = "grep -v 'version update.cf' /var/cfengine/promise_summary.log | tail -n 1"
    exec_id = _exec_create(engine, container, ["bash", "-c", command])
    line = engine.api.exec_start(exec_id).decode("utf-8", "replace")
    match = next((m for m in (pattern.search(line) for pattern in COMPLIANCE) if m), None)
    if not match:
        return None
    kept, repaired, not_kept = (float(g) for g in match.groups())
    return {"kept": kept, "repaired": repaired, "notKept": not_kept}


def run(request: dict, masterfiles_dir: str | None = None) -> None:
    """Run policy: rebuild (unless just built) and redeploy the current edits, then run the agent on
    every host (hub first) until a run repairs nothing, at most the environment's maxRuns times."""
    env, engine = request["environment"], client()
    hosts = env.get("hosts") or []
    hub_host = next((h for h in hosts if h["id"] == env.get("hub")), hosts[0] if hosts else None)
    containers = _labelled(engine, env)
    only = set(request.get("hosts") or [h["id"] for h in hosts])
    # The hosts to run, and the hub that serves them, have to be up.
    needed = [h for h in hosts if h["id"] in only or h is hub_host]
    missing = [h["name"] for h in needed if h["id"] not in containers or containers[h["id"]].status != "running"]
    if hub_host is None or missing:
        raise RunnerError(f"Start the environment first ({', '.join(missing) or 'no hosts'} not running)")
    hub = containers[hub_host["id"]]
    with built_policy(request, masterfiles_dir) as built:
        _deploy_checked(engine, hub, built, hub_host, request["content"]["project"])
    # Where each block's lines are, to trace errors back to blocks.
    from cfpb_compiler import compile_project

    source_map: dict = {}
    project = request["content"]["project"]
    policies = compile_project(project, source_map=source_map)
    block_files = {
        item: file["id"]
        for file in project.get("files", [])
        for item in [b["instanceId"] for b in file.get("blocks", [])] + [g["id"] for g in file.get("groups", [])]
    }
    periodic = periodic_blocks(project)
    dotenv = read_dotenv(request.get("envFile"))
    max_runs = env.get("maxRuns") if isinstance(env.get("maxRuns"), int) and 1 <= env["maxRuns"] <= 10 else MAX_RUNS
    for host in sorted(hosts, key=lambda h: h is not hub_host):
        if host["id"] not in only:
            continue
        container, environment = containers[host["id"]], host_env(env, host, dotenv)
        emit("host", host=host["id"], state="running")
        result = None
        problems: dict[tuple, dict] = {}
        repairing: set[str] = set()
        for number in range(1, max_runs + 1):
            emit("step", host=host["id"], step="run", message=f"Run {number} of {max_runs}")
            # update.cf's errors are problems too (its compliance isn't in the summary we read).
            updating: list[str] = []
            run_in(
                engine, container, f"{CFENGINE}/cf-agent -KI -f update.cf", host["id"], "agent", environment, updating
            )
            output: list[str] = []
            code = run_in(engine, container, f"{CFENGINE}/cf-agent -KI", host["id"], "agent", environment, output)
            result = {**(_compliance(engine, container) or {}), "exit": code, "run": number}
            emit("result", host=host["id"], **result)
            found = [
                *find_problems(updating, source_map, block_files),
                *find_problems(output, source_map, block_files, policies),
            ]
            add_problems(problems, found, number)
            repairing = find_repairs(output, source_map, policies)
            if code != 0 or result.get("repaired", 0) == 0:
                break
            # Only blocks with How often still repair: they would on every run here.
            if number > 1 and repairing and repairing <= periodic:
                break
        # Every run's: a promise that failed in the first run isn't always tried again (a restart
        # behind a change that's done by then), and a later run then looks clean.
        emit("problems", host=host["id"], problems=list(problems.values()))
        # Done unless the agent itself failed; still repairing after MAX_RUNS is "not converged" (an
        # Enterprise hub repairs a little on every run).
        # Blocks with How often repairing every run count as converged: test runs ignore locks.
        settled = result.get("repaired", 1) == 0 if result else False
        only_periodic = bool(repairing) and repairing <= periodic
        converged = bool(result) and result["exit"] == 0 and (settled or only_periodic)
        failed = not result or result["exit"] != 0
        emit(
            "host",
            host=host["id"],
            state="failed" if failed else "done",
            converged=converged,
            # In the last run: blocks repairing that shouldn't, and those with How often.
            stillRepairing=sorted(repairing - periodic) if not settled else [],
            everyRun=sorted(repairing & periodic) if not settled else [],
        )
    emit("done")


def test(request: dict) -> None:
    """Run Test: Start what isn't up yet, then run the policy everywhere."""
    with built_policy(request) as masterfiles_dir:
        up(request, finish=False, masterfiles_dir=masterfiles_dir)
        run(request, masterfiles_dir)


def reset(request: dict) -> None:
    """Recreate: removes `hosts`' containers, then sets them up fresh and runs the policy on them.
    A new hub has new keys, so the other clients bootstrap again (see `up`) and run too."""
    env, engine = request["environment"], client()
    only = set(request.get("hosts") or [])
    if not only:
        raise RunnerError("Recreate needs the hosts to recreate")
    containers = _labelled(engine, env)
    for host_id in only:
        if host_id in containers:
            emit("step", host=host_id, step="destroy", message=f"Removing {containers[host_id].name}")
            containers[host_id].remove(force=True)
            emit("host", host=host_id, state="absent")
    hosts = env.get("hosts") or []
    hub_host = next((h for h in hosts if h["id"] == env.get("hub")), hosts[0] if hosts else None)
    if hub_host and hub_host["id"] in only:
        only |= {host["id"] for host in hosts if host["id"] in containers}
    test({**request, "hosts": sorted(only)})


def execute(request: dict) -> None:
    """The terminal: runs a shell command on the chosen hosts, one after another, streaming each
    one's output; emits a `result`-free `exec` event with its exit code."""
    env, engine = request["environment"], client()
    command = request.get("command")
    if not isinstance(command, str) or not command.strip():
        raise RunnerError("No command to run")
    containers = _labelled(engine, env)
    dotenv = read_dotenv(request.get("envFile"))
    only = set(request.get("hosts") or [])
    for host in env.get("hosts") or []:
        if only and host["id"] not in only:
            continue
        container = containers.get(host["id"])
        if container is None or container.status != "running":
            emit("log", host=host["id"], stream="exec", line=f"{host['name']} isn't running")
            continue
        emit("log", host=host["id"], stream="command", line=f"$ {command}")
        code = run_in(engine, container, command, host["id"], "exec", host_env(env, host, dotenv))
        emit("exec", host=host["id"], exit=code)
    emit("done")


def status(request: dict) -> dict:
    """Each host's container, as Docker sees it (found by label)."""
    env, engine = request["environment"], client()
    containers = _labelled(engine, env)
    hosts = {}
    for host in env.get("hosts") or []:
        container = containers.get(host["id"])
        if container is None:
            hosts[host["id"]] = {"state": "absent"}
            continue
        networks = container.attrs.get("NetworkSettings", {}).get("Networks", {})
        ip = (networks.get(network_name(env)) or {}).get("IPAddress") or None
        hosts[host["id"]] = {"state": container.status, "container": container.name, "ip": ip}
    return {"hosts": hosts}


def stop(request: dict) -> None:
    """Stops the environment's containers (or only `hosts`); they keep what's installed."""
    only = set(request.get("hosts") or [])
    for host_id, container in _labelled(client(), request["environment"]).items():
        if only and host_id not in only:
            continue
        emit("step", host=host_id, step="stop", message=f"Stopping {container.name}")
        container.stop(timeout=5)
        emit("host", host=host_id, state="exited", container=container.name)
    emit("done")


def start(request: dict) -> None:
    """Starts stopped containers again (or only `hosts`): already installed and bootstrapped."""
    env, engine = request["environment"], client()
    only = set(request.get("hosts") or [])
    for host_id, container in _labelled(engine, env).items():
        if only and host_id not in only:
            continue
        emit("step", host=host_id, step="start", message=f"Starting {container.name}")
        container.start()
        emit("host", host=host_id, state="ready", container=container.name, ip=_ip(engine, container, env))
    emit("done")


def destroy(request: dict) -> None:
    """Removes the environment's containers (or only `hosts`) and, when all go, its network."""
    env, engine = request["environment"], client()
    only = set(request.get("hosts") or [])
    for host_id, container in _labelled(engine, env).items():
        if only and host_id not in only:
            continue
        emit("step", host=host_id, step="destroy", message=f"Removing {container.name}")
        container.remove(force=True)
        emit("host", host=host_id, state="absent")
    if not only:
        for network in engine.networks.list(names=[network_name(env)]):
            network.remove()
    emit("done")
