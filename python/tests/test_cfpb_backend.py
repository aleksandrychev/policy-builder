"""Tests for the sidecar's stdin/stdout contract: `format`, `init` and `compile`."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import cfpb_backend
from cfpb_backend import InitFailed, add_build_modules, main

UNFORMATTED = 'bundle agent main\n{\n  reports:\n  "hello"    ;\n}\n'
FORMATTED = 'bundle agent main\n{\n  reports:\n    "hello";\n}\n'

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
# Downloads masterfiles; opt in with CFPB_NETWORK_TESTS=1.
network = pytest.mark.skipif(os.environ.get("CFPB_NETWORK_TESTS") != "1", reason="set CFPB_NETWORK_TESTS=1")


def _run(argv: list[str], stdin: str, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str, str]:
    """Run the sidecar in-process, returning (exit code, stdout, stderr)."""
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    monkeypatch.setattr("sys.stdout", stdout)
    monkeypatch.setattr("sys.stderr", stderr)

    return main(argv), stdout.getvalue(), stderr.getvalue()


# --- format ---


def test_formats_policy(monkeypatch: pytest.MonkeyPatch):
    code, stdout, stderr = _run(["format"], UNFORMATTED, monkeypatch)

    assert code == 0
    assert stdout == FORMATTED
    assert stderr == ""


def test_no_subcommand_means_format(monkeypatch: pytest.MonkeyPatch):
    code, stdout, _ = _run([], UNFORMATTED, monkeypatch)

    assert code == 0
    assert stdout == FORMATTED


def test_cli_without_subcommand_still_formats():
    result = subprocess.run(
        [sys.executable, "-m", "cfpb_backend"],
        input=UNFORMATTED,
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[1],
    )

    assert (result.returncode, result.stdout) == (0, FORMATTED)


def test_leaves_formatted_policy_alone(monkeypatch: pytest.MonkeyPatch):
    code, stdout, _ = _run(["format"], FORMATTED, monkeypatch)

    assert code == 0
    assert stdout == FORMATTED


def test_reports_a_syntax_error_on_stderr(monkeypatch: pytest.MonkeyPatch):
    code, stdout, stderr = _run(["format"], "bundle agent {{{ broken\n", monkeypatch)

    assert code == 1
    # Nothing on stdout, so a failure can never be mistaken for formatted policy.
    assert stdout == ""
    assert "Syntax error at line 1, column 1" in stderr


def test_accepts_empty_input(monkeypatch: pytest.MonkeyPatch):
    code, _, stderr = _run(["format"], "", monkeypatch)

    assert code == 0
    assert stderr == ""


def test_unexpected_errors_become_one_line_on_stderr(monkeypatch: pytest.MonkeyPatch):
    """A sidecar fault must not leak a traceback: stderr is shown verbatim in the UI."""

    def explode(*_args):
        raise RuntimeError("tree-sitter went sideways")

    monkeypatch.setattr("cfpb_backend.format_policy_fin_fout", explode)
    code, stdout, stderr = _run(["format"], FORMATTED, monkeypatch)

    assert code == 2
    assert stdout == ""
    assert stderr == "Formatting backend failed: RuntimeError: tree-sitter went sideways\n"


# --- init ---


def _options(directory: Path, **overrides) -> dict:
    return {
        "directory": str(directory),
        "name": "Web servers",
        "description": "Policy for the web tier",
        "masterfiles": "no",
        "git": False,
        **overrides,
    }


def _init(options, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str, str]:
    return _run(["init"], options if isinstance(options, str) else json.dumps(options), monkeypatch)


def _cfbs_json(directory: Path) -> dict:
    return json.loads((directory / "cfbs.json").read_text())


def test_init_without_masterfiles_or_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    code, stdout, stderr = _init(_options(project), monkeypatch)

    assert code == 0, stderr
    assert json.loads(stdout) == {"path": str(project), "masterfiles": None}
    assert _cfbs_json(project) == {
        "name": "Web servers",
        "description": "Policy for the web tier",
        "type": "policy-set",
        "git": False,
        "build": [],
    }
    assert sorted(os.listdir(project)) == ["cfbs.json"]
    # cfbs's chatter went to stderr, not into the JSON result.
    assert "Initialized an empty project" in stderr


def test_init_into_an_existing_empty_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    code, stdout, stderr = _init(_options(tmp_path), monkeypatch)

    assert code == 0, stderr
    assert json.loads(stdout)["path"] == str(tmp_path)
    assert _cfbs_json(tmp_path)["name"] == "Web servers"


def test_init_restores_the_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    before = os.getcwd()
    _init(_options(tmp_path / "project"), monkeypatch)

    assert os.getcwd() == before


def _log(directory: Path, format: str) -> list[str]:
    return subprocess.run(
        ["git", "log", f"--format={format}"], cwd=directory, capture_output=True, text=True, check=True
    ).stdout.splitlines()


@needs_git
def test_init_with_git_makes_one_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    code, stdout, stderr = _init(_options(project, git=True), monkeypatch)

    assert code == 0, stderr
    assert json.loads(stdout) == {"path": str(project), "masterfiles": None}
    assert _cfbs_json(project)["git"] is True
    assert _log(project, "%s") == ["Initialized a new CFEngine Build project"]
    tracked = subprocess.run(["git", "ls-files"], cwd=project, capture_output=True, text=True).stdout
    assert tracked.split() == ["cfbs.json"]


CONTENT = {
    "project": {
        "schema_version": 1,
        "folders": [],
        "files": [{"id": "f1", "name": "Web", "namespace": "web", "path": "./web.cf", "blocks": []}],
    },
    "modules": [{"name": "./web.cf", "added_by": "cfbs add", "steps": ["policy_files services/cfbs/web.cf"]}],
}


@needs_git
def test_init_writes_the_builder_content_before_committing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    code, _stdout, stderr = _init(_options(project, git=True, content=CONTENT), monkeypatch)

    assert code == 0, stderr
    config = _cfbs_json(project)
    # cfbs.json stays plain cfbs; the builder's data, plus what it generated, is beside it.
    assert "meta" not in config
    project_data = json.loads((project / ".policy-builder" / "project.json").read_text())
    assert project_data == {**CONTENT["project"], "generated": ["./web.cf"]}
    assert config["build"] == CONTENT["modules"]
    assert "Generated by CFEngine Policy Builder" in (project / "web.cf").read_text()
    tracked = subprocess.run(["git", "ls-files"], cwd=project, capture_output=True, text=True).stdout
    assert tracked.split() == [".policy-builder/project.json", "cfbs.json", "web.cf"]
    status = subprocess.run(["git", "status", "--porcelain"], cwd=project, capture_output=True, text=True).stdout
    assert status == ""
    # LF everywhere, also on Windows: the policy goes to Linux hosts.
    written = [path for path in project.rglob("*") if path.is_file() and ".git" not in path.parts]
    assert [path.name for path in written if b"\r\n" in path.read_bytes()] == []


@needs_git
def test_init_adds_the_build_modules_before_the_first_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    seen = {}

    def add_build_modules(directory: str, modules: list) -> list[str]:
        # As cfbs add: it would commit in a git project, and there's no repository yet.
        config = json.loads((Path(directory) / "cfbs.json").read_text())
        seen["git"] = config["git"]
        config["build"].append({"name": "promise-type-http", "added_by": "cfbs add"})
        (Path(directory) / "cfbs.json").write_text(json.dumps(config))
        return [m["name"] for m in modules]

    monkeypatch.setattr(cfpb_backend, "add_build_modules", add_build_modules)
    content = {**CONTENT, "buildModules": [{"name": "promise-type-http"}]}
    code, _stdout, stderr = _init(_options(project, git=True, content=content), monkeypatch)

    assert code == 0, stderr
    assert seen == {"git": False}
    config = _cfbs_json(project)
    assert config["git"] is True
    # As a save orders them: cfbs's modules, then the builder's own policy.
    assert [entry["name"] for entry in config["build"]] == ["promise-type-http", "./web.cf"]
    assert _log(project, "%s") == ["Initialized a new CFEngine Build project"]
    status = subprocess.run(["git", "status", "--porcelain"], cwd=project, capture_output=True, text=True).stdout
    assert status == ""


def test_init_rejects_malformed_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    code, _stdout, _stderr = _init(_options(project, content={"project": []}), monkeypatch)

    assert code == 2
    assert not project.exists()


@needs_git
def test_init_falls_back_to_the_policy_builder_git_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(variable, raising=False)
    project = tmp_path / "project"
    code, _, stderr = _init(_options(project, git=True), monkeypatch)

    assert code == 0, stderr
    [author] = _log(project, "%an <%ae>")
    assert author == "CFEngine Policy Builder <>"


def test_init_refuses_a_non_empty_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "notes.txt").write_text("keep me")
    code, stdout, stderr = _init(_options(tmp_path), monkeypatch)

    assert code == 2
    assert stdout == ""
    assert "isn't an empty folder" in stderr
    assert os.listdir(tmp_path) == ["notes.txt"]


@pytest.mark.parametrize(
    "stdin",
    [
        "not json",
        "[]",
        json.dumps({"directory": "relative/path", "name": "x", "description": "", "masterfiles": "no", "git": False}),
        json.dumps({"name": "x", "description": "", "masterfiles": "no", "git": False}),
        json.dumps(
            {"directory": "/nope/missing/parent", "name": "x", "description": "", "masterfiles": "no", "git": 0}
        ),
    ],
)
def test_init_rejects_invalid_input(stdin: str, monkeypatch: pytest.MonkeyPatch):
    code, stdout, stderr = _init(stdin, monkeypatch)

    assert code == 2
    assert stdout == ""
    assert len(stderr.strip().splitlines()) == 1


@pytest.mark.parametrize("overrides", [{"masterfiles": "3.24.x"}, {"name": "  "}, {"git": "yes"}])
def test_init_rejects_bad_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict):
    project = tmp_path / "project"
    code, _, _ = _init(_options(project, **overrides), monkeypatch)

    assert code == 2
    assert not project.exists()


def test_init_rejects_a_missing_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    code, _, stderr = _init(_options(tmp_path / "missing" / "project"), monkeypatch)

    assert code == 2
    assert "Parent folder doesn't exist" in stderr


def _fail_after_writing(directory: str, masterfiles: str):
    Path(directory, "cfbs.json").write_text("{}")
    Path(directory, "modules").mkdir()
    raise cfpb_backend.InitFailed("Couldn't download masterfiles 3.27.1 — check your network connection.")


@pytest.mark.parametrize("existed", [False, True])
def test_init_cleans_up_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existed: bool):
    project = tmp_path / "project"
    if existed:
        project.mkdir()
    monkeypatch.setattr("cfpb_backend._run_cfbs_init", _fail_after_writing)
    code, stdout, stderr = _init(_options(project), monkeypatch)

    assert code == 1
    assert stdout == ""
    assert stderr.strip().splitlines()[-1] == "Couldn't download masterfiles 3.27.1 — check your network connection."
    if existed:
        assert os.listdir(project) == []
    else:
        assert not project.exists()


def test_init_cleans_up_after_an_unexpected_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def explode(*_args):
        raise OSError("disk full")

    project = tmp_path / "project"
    monkeypatch.setattr("cfpb_backend._update_cfbs_json", explode)
    code, _, stderr = _init(_options(project), monkeypatch)

    assert code == 1
    assert stderr.strip().splitlines()[-1] == "Init failed: OSError: disk full"
    assert not project.exists()


def _exit_after_writing(error: BaseException):
    def init(directory: str, masterfiles: str):
        Path(directory, "cfbs.json").write_text("{}")
        raise error

    return init


def test_init_cleans_up_when_cfbs_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    monkeypatch.setattr("cfpb_backend._run_cfbs_init", _exit_after_writing(SystemExit(1)))
    code, _, stderr = _init(_options(project), monkeypatch)

    assert code == 1
    assert stderr.strip().splitlines()[-1] == "Init failed: SystemExit: 1"
    assert not project.exists()


def test_init_cleans_up_when_terminated_and_still_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    monkeypatch.setattr("cfpb_backend._run_cfbs_init", _exit_after_writing(cfpb_backend.Terminated(143)))
    with pytest.raises(cfpb_backend.Terminated):
        _init(_options(project), monkeypatch)
    assert not project.exists()


def test_init_reports_a_cfbs_download_failure_as_a_network_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def offline(*_args, **_kwargs):
        raise __import__("cfbs.utils").utils.CFBSNetworkError("Failed to get JSON from 'https://example'")

    import cfbs.index

    monkeypatch.setattr(cfbs.index, "get_or_read_json", offline)
    monkeypatch.setattr(cfbs.index, "get_json", offline)
    project = tmp_path / "project"
    code, _, stderr = _init(_options(project, masterfiles="3.27.1"), monkeypatch)

    assert code == 1
    assert stderr.strip().splitlines()[-1] == "Couldn't download masterfiles 3.27.1 — check your network connection."
    assert not project.exists()


@network
@pytest.mark.parametrize("masterfiles", ["3.27.1", "master"])
def test_init_with_masterfiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, masterfiles: str):
    project = tmp_path / "project"
    code, stdout, stderr = _init(_options(project, masterfiles=masterfiles), monkeypatch)

    assert code == 0, stderr
    entry = json.loads(stdout)["masterfiles"]
    assert entry["name"] == "masterfiles"
    assert entry == _cfbs_json(project)["build"][0]
    assert entry.get("version", entry.get("branch")) == masterfiles


# --- compile ---


def test_compile_returns_each_files_policy(monkeypatch: pytest.MonkeyPatch):
    code, stdout, stderr = _run(["compile"], json.dumps(CONTENT["project"]), monkeypatch)

    assert code == 0, stderr
    files = json.loads(stdout)["files"]
    assert list(files) == ["./web.cf"]
    assert "Generated by CFEngine Policy Builder" in files["./web.cf"]


def test_compile_reports_bad_input_in_one_line(monkeypatch: pytest.MonkeyPatch):
    code, stdout, stderr = _run(["compile"], json.dumps({"files": [{"path": "./x.cf"}]}), monkeypatch)

    assert code == 1
    assert stdout == ""
    assert stderr.strip().splitlines() == ["Couldn't generate the policy: Every file needs a path and a namespace"]


# --- init: a module project ---

MODULE_CONTENT = {
    "project": {**CONTENT["project"], "name": "Web servers", "module_name": "web-servers"},
    "modules": CONTENT["modules"],
    "provided": {
        "description": "Policy for the web tier",
        "tags": ["policy-builder"],
        "steps": ["copy ./web.cf services/cfbs/web-servers/web.cf", "policy_files services/cfbs/web-servers/"],
    },
}


@needs_git
def test_init_writes_a_module_project_without_cfbs_init_or_masterfiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    project = tmp_path / "project"
    code, stdout, stderr = _init(_options(project, git=True, type="module", content=MODULE_CONTENT), monkeypatch)

    assert code == 0, stderr
    assert json.loads(stdout) == {"path": str(project), "masterfiles": None}
    config = _cfbs_json(project)
    # cfbs validates a module's name: it's the module name; the display name stays in project.json.
    assert config["type"] == "module"
    assert config["name"] == "web-servers"
    assert "build" not in config
    assert config["provides"] == {"web-servers": MODULE_CONTENT["provided"]}
    assert json.loads((project / ".policy-builder" / "project.json").read_text())["name"] == "Web servers"
    tracked = subprocess.run(["git", "ls-files"], cwd=project, capture_output=True, text=True).stdout
    assert tracked.split() == [".policy-builder/project.json", "cfbs.json", "web.cf"]


def test_init_refuses_a_module_without_a_valid_module_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    content = {**MODULE_CONTENT, "project": {**MODULE_CONTENT["project"], "module_name": "Web Servers"}}
    code, _stdout, stderr = _init(_options(tmp_path / "project", type="module", content=content), monkeypatch)

    assert code == 2
    assert "module name" in stderr


@network
def test_masterfiles_returns_the_entry_cfbs_init_writes(monkeypatch: pytest.MonkeyPatch):
    code, stdout, stderr = _run(["masterfiles"], json.dumps({"version": "3.27.1"}), monkeypatch)

    assert code == 0, stderr
    entry = json.loads(stdout)
    assert entry["name"] == "masterfiles" and entry["version"] == "3.27.1"


def test_masterfiles_refuses_a_bad_version(monkeypatch: pytest.MonkeyPatch):
    code, _stdout, _stderr = _run(["masterfiles"], json.dumps({"version": "3.27.x"}), monkeypatch)

    assert code == 2


# What main runs in place of a command: something slow with cleanup to do.
SLOW_COMMAND = """
import sys, time, cfpb_backend
def slow():
    try:
        print("started", flush=True)
        time.sleep(30)
    finally:
        print("cleaned up", flush=True)
cfpb_backend.format_command = slow
sys.exit(cfpb_backend.main(["format"]))
"""


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to catch")
def test_sigterm_runs_the_cleanup_before_exiting():
    process = subprocess.Popen([sys.executable, "-c", SLOW_COMMAND], stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline() == "started\n"
    process.terminate()
    stdout, _ = process.communicate(timeout=10)
    assert stdout == "cleaned up\n"
    assert process.returncode == 143


def test_modules_takes_a_project_and_module_names(tmp_path, monkeypatch: pytest.MonkeyPatch):
    # Nothing runs for a folder without cfbs.json, or a name cfbs wouldn't take.
    request = lambda **parts: json.dumps({"directory": str(tmp_path), **parts})
    assert _run(["modules"], request(add=["delete-files"]), monkeypatch)[0] == 2
    (tmp_path / "cfbs.json").write_text("{}")
    assert _run(["modules"], request(add=["../evil"]), monkeypatch)[0] == 2
    code, stdout, _ = _run(["modules"], request(add=[], remove=[]), monkeypatch)
    assert code == 0 and json.loads(stdout) == {"added": [], "removed": []}


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_add_build_modules_adds_them_with_cfbs_and_writes_their_answers(tmp_path, monkeypatch: pytest.MonkeyPatch):
    import subprocess

    monkeypatch.setenv("CFBS_GLOBAL_DIR", str(tmp_path / "cfbs-global"))
    # A module in a local git repository, listed by a custom index: cfbs adds it offline.
    repo = tmp_path / "tiny-module"
    repo.mkdir()
    (repo / "policy.cf").write_text("bundle agent tiny_main {}\n")
    git = lambda *args: subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "Tiny")
    question = {
        "type": "string",
        "variable": "greeting",
        "namespace": "tiny",
        "bundle": "main",
        "label": "Greeting",
        "question": "Say what?",
    }
    entry = {"description": "Tiny", "tags": [], "repo": f"file://{repo}", "by": "x", "version": "1.0.0"}
    entry |= {
        "commit": git("rev-parse", "HEAD"),
        "steps": ["copy policy.cf services/tiny/policy.cf"],
        "input": [question],
    }
    project = tmp_path / "project"
    project.mkdir()
    (project / "index.json").write_text(json.dumps({"type": "index", "index": {"tiny-module": entry}}))
    (project / "cfbs.json").write_text(
        json.dumps({"name": "t", "description": "t", "type": "policy-set", "index": "./index.json", "build": []})
    )

    added = add_build_modules(str(project), [{"name": "tiny-module", "input": {"greeting": "hi"}}])

    assert added == ["tiny-module"]
    assert [e["name"] for e in json.loads((project / "cfbs.json").read_text())["build"]] == ["tiny-module"]
    assert json.loads((project / "tiny-module" / "input.json").read_text()) == [{**question, "response": "hi"}]
    with pytest.raises(InitFailed, match="Invalid module name"):
        add_build_modules(str(project), [{"name": "../evil"}])


def test_what_cfbs_writes_has_lf_line_endings(tmp_path: Path):
    import builtins

    original = builtins.open
    # Text mode would write CRLF on Windows, and cfbs doesn't ask for LF.
    with cfpb_backend._cfbs_session(str(tmp_path), ["status"]):
        with open(tmp_path / "cfbs.json", "w", encoding="utf-8") as file:
            file.write('{\n  "name": "x"\n}\n')
        with open(tmp_path / "cfbs.json", "a") as file:
            file.write("\n")
    assert (tmp_path / "cfbs.json").read_bytes() == b'{\n  "name": "x"\n}\n\n'
    # Only while cfbs runs.
    assert builtins.open is original


def test_programs_cfbs_starts_write_to_stderr_not_the_result_channel(tmp_path: Path, capfd: pytest.CaptureFixture):
    # As cfbs runs git: no stdout argument, so the child inherits ours.
    with cfpb_backend._cfbs_session(str(tmp_path), ["status"]):
        child = subprocess.run([sys.executable, "-c", "print('from the child')"])
    print("result")

    assert child.returncode == 0
    out, err = capfd.readouterr()
    assert out == "result\n"
    assert "from the child" in err


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_cfbs_commits_with_a_fallback_identity_where_git_has_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # A fresh machine: no user.name or user.email anywhere git looks.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    for variable in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
    project = tmp_path / "project"
    project.mkdir()
    (project / "cfbs.json").write_text('{"name": "p", "type": "policy-set", "git": true, "build": []}')
    subprocess.run(["git", "init", "--quiet"], cwd=project, check=True)
    # Never a name or email made up from the host (as on Windows): config or nothing.
    subprocess.run(["git", "config", "user.useConfigOnly", "true"], cwd=project, check=True)

    def cfbs_main():  # commits as cfbs does, with the environment Windows passes (no empty variables)
        environment = {key: value for key, value in os.environ.items() if value}
        command = ["git", "commit", "--quiet", "--allow-empty", "-m", "Added module"]
        return subprocess.run(command, cwd=project, env=environment).returncode

    monkeypatch.setattr("cfbs.main.main", cfbs_main)

    cfpb_backend._run_cfbs(str(project), ["add", "example"], "example")

    log = subprocess.run(["git", "log", "--format=%an <%ae> %cn <%ce>"], cwd=project, capture_output=True, text=True)
    assert log.stdout.strip() == "CFEngine Policy Builder <> CFEngine Policy Builder <>"
    # Only while cfbs runs.
    assert "GIT_CONFIG_PARAMETERS" not in os.environ
