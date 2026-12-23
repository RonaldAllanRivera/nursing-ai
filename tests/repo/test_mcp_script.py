"""scripts/mcp-stdio.sh starts the stdio server against the local database and prints nothing.

Nothing real runs: `docker` and `uv` are small stand-ins on a PATH that holds only them and the
plain tools the script needs. The script is copied under a scratch folder so its own `.env` is
the one the test writes, never the repo's.
"""

import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "mcp-stdio.sh"
PLAIN_TOOLS = ("bash", "sh", "env", "grep", "head", "cut", "sed", "tr", "dirname", "cat")
SECRET = "password-from-the-environment"  # noqa: S105
FILE_SECRET = "password-from-the-dotenv"  # noqa: S105

DOCKER = """#!/bin/sh
echo "$@" >> "$FAKE_DIR/docker.log"
if [ -n "${FAKE_DOCKER_FAILS:-}" ]; then
  echo "docker: no such service" >&2
  exit 1
fi
echo "${FAKE_DOCKER_ADDRESS-127.0.0.1:55499}"
"""

UV = """#!/bin/sh
{
  echo "ARGS=$*"
  echo "PWD=$(pwd)"
  echo "DATABASE_URL=$DATABASE_URL"
  echo "VIRTUAL_ENV=${VIRTUAL_ENV-unset}"
} > "$FAKE_DIR/uv.log"
"""


@dataclass
class Sandbox:
    root: Path
    bin: Path
    home: Path
    fake: Path

    def run(self, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.home),
            "FAKE_DIR": str(self.fake),
            **extra,
        }
        return subprocess.run(  # noqa: S603
            [str(self.root / "scripts" / "mcp-stdio.sh")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            cwd=self.fake,
        )

    def uv_log(self) -> dict[str, str]:
        lines = (self.fake / "uv.log").read_text().splitlines()
        return dict(line.split("=", 1) for line in lines)

    def docker_log(self) -> list[str]:
        return (self.fake / "docker.log").read_text().splitlines()


def _write_exe(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "scripts" / "mcp-stdio.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in PLAIN_TOOLS:
        found = shutil.which(tool)
        assert found, tool
        (bin_dir / tool).symlink_to(found)
    _write_exe(bin_dir / "docker", DOCKER)
    _write_exe(bin_dir / "uv", UV)
    fake = tmp_path / "fake"
    fake.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    return Sandbox(root, bin_dir, home, fake)


def test_the_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)
    assert SCRIPT.read_text().startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in SCRIPT.read_text()


def test_the_start_script_prints_nothing_of_its_own(sandbox: Sandbox) -> None:
    done = sandbox.run(POSTGRES_PASSWORD=SECRET, VIRTUAL_ENV="/somewhere/else/.venv")
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    log = sandbox.uv_log()
    assert log["ARGS"] == "run --quiet --frozen --package nursing-mcp python -m nursing_mcp stdio"
    assert log["DATABASE_URL"] == f"postgresql+asyncpg://app:{SECRET}@127.0.0.1:55499/app"
    assert Path(log["PWD"]).resolve() == sandbox.root.resolve()
    assert log["VIRTUAL_ENV"] == "unset"
    assert sandbox.docker_log() == ["compose -p nursing-ai-0 port db 5432"]


def test_a_failing_docker_stops_the_script_with_a_message_on_stderr(sandbox: Sandbox) -> None:
    done = sandbox.run(POSTGRES_PASSWORD=SECRET, FAKE_DOCKER_FAILS="1")
    assert done.returncode != 0
    assert done.stdout == ""
    assert done.stderr.strip()
    assert SECRET not in done.stderr
    assert not (sandbox.fake / "uv.log").exists()


def test_an_empty_answer_from_docker_is_refused(sandbox: Sandbox) -> None:
    done = sandbox.run(FAKE_DOCKER_ADDRESS="")
    assert done.returncode != 0
    assert done.stdout == ""
    assert "database" in done.stderr
    assert not (sandbox.fake / "uv.log").exists()


def test_the_port_offset_picks_the_compose_project(sandbox: Sandbox) -> None:
    sandbox.run(PORT_OFFSET="2", FAKE_DOCKER_ADDRESS="127.0.0.1:55452")
    assert sandbox.docker_log() == ["compose -p nursing-ai-2 port db 5432"]
    assert sandbox.uv_log()["DATABASE_URL"].endswith("@127.0.0.1:55452/app")


def test_a_wildcard_address_from_docker_becomes_this_computer(sandbox: Sandbox) -> None:
    for answer in ("0.0.0.0:55432", "[::]:55432"):
        done = sandbox.run(FAKE_DOCKER_ADDRESS=answer)
        assert done.returncode == 0, done.stderr
        assert sandbox.uv_log()["DATABASE_URL"].endswith("@127.0.0.1:55432/app")


def _database_url(sandbox: Sandbox, **env: str) -> str:
    """Runs the script afresh (a stale log can't pass) and returns the URL it handed to uv."""
    (sandbox.fake / "uv.log").unlink(missing_ok=True)
    done = sandbox.run(**env)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    return sandbox.uv_log()["DATABASE_URL"]


def test_the_password_comes_from_the_environment_then_the_dotenv_then_the_default(
    sandbox: Sandbox,
) -> None:
    env_file = sandbox.root / ".env"
    env_file.write_text(
        f'OTHER="not this"\nPOSTGRES_PASSWORD={FILE_SECRET}\nANTHROPIC_API_KEY=sk-nope\n'
    )
    assert f":{SECRET}@" in _database_url(sandbox, POSTGRES_PASSWORD=SECRET)
    assert f":{FILE_SECRET}@" in _database_url(sandbox)
    env_file.write_text(f'POSTGRES_PASSWORD="{FILE_SECRET}"\n')
    assert f":{FILE_SECRET}@" in _database_url(sandbox)
    env_file.write_text("OTHER=1\n")
    assert ":localdev@" in _database_url(sandbox)
    env_file.unlink()
    assert ":localdev@" in _database_url(sandbox)


def test_the_dotenv_is_never_sourced_or_echoed(sandbox: Sandbox) -> None:
    marker = sandbox.fake / "sourced"
    (sandbox.root / ".env").write_text(f"POSTGRES_PASSWORD={FILE_SECRET}\ntouch {marker}\n")
    done = sandbox.run()
    assert not marker.exists()
    assert FILE_SECRET not in done.stdout + done.stderr


def test_uv_is_found_in_the_home_folder_when_it_is_not_on_the_path(sandbox: Sandbox) -> None:
    (sandbox.bin / "uv").unlink()
    done = sandbox.run()
    assert done.returncode != 0
    assert done.stdout == ""
    assert "uv" in done.stderr
    _write_exe(sandbox.home / ".local" / "bin" / "uv", UV)
    done = sandbox.run()
    assert (done.returncode, done.stdout) == (0, "")
    assert json.dumps(sandbox.uv_log()["ARGS"]).startswith('"run --quiet')
