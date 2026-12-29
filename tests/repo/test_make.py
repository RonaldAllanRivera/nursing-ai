"""The Makefile computes ports from PORT_OFFSET, rejects bad offsets and never leaks .env."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CANARY = "FAKE-canary"
FAKE_ENV = (
    f"ANTHROPIC_API_KEY=sk-ant-{CANARY}-123\nAI_MODE=replay\nAI_MONTHLY_CAP_USD=7\nPORT_OFFSET=0\n"
)
# Stands in for uv: prints what the recipe handed it ("unset" when a variable is absent).
FAKE_UV = """#!/bin/sh
echo "DATABASE_URL=${DATABASE_URL-unset}"
echo "AI_MODE=${AI_MODE-unset}"
echo "AI_MONTHLY_CAP_USD=${AI_MONTHLY_CAP_USD-unset}"
echo "ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY-unset}"
if [ -n "${EVAL_GLOSSARY_DATABASE_URL-}" ]; then
  echo "EVAL_GLOSSARY_DATABASE_URL=$EVAL_GLOSSARY_DATABASE_URL"
fi
echo "uv $*"
"""
LOCAL_URL = "postgresql+asyncpg://app:localdev@127.0.0.1:55432/app"


def run_make(
    *args: str,
    cwd: Path = ROOT,
    extra_env: dict[str, str] | None = None,
    typed: str | None = None,
) -> subprocess.CompletedProcess[str]:
    dropped = (
        "MAKEFLAGS",
        "MAKELEVEL",
        "PORT_OFFSET",
        "AI_MODE",
        "AI_MONTHLY_CAP_USD",
        "ANTHROPIC_API_KEY",
        "DATABASE_URL",
        "EVAL_GLOSSARY_DATABASE_URL",
        "POSTGRES_PASSWORD",
    )
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env.update(extra_env or {})
    return subprocess.run(  # noqa: S603
        ["make", "-s", *args],  # noqa: S607
        cwd=cwd,
        env=env,
        input=typed,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    shutil.copy(ROOT / "Makefile", tmp_path / "Makefile")
    (tmp_path / ".env").write_text(FAKE_ENV)
    # The Makefile puts .tools/bin first on PATH, so this uv stands in for the real one.
    fake_bin = tmp_path / ".tools" / "bin"
    fake_bin.mkdir(parents=True)
    uv = fake_bin / "uv"
    uv.write_text(FAKE_UV)
    uv.chmod(0o755)
    return tmp_path


def test_ports_follow_port_offset() -> None:
    result = run_make("ports", "PORT_OFFSET=2")
    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout.splitlines() == [
        "COMPOSE_PROJECT_NAME=nursing-ai-2",
        "WEB_PORT=5193",
        "API_PORT=8020",
        "DB_PORT=55452",
    ]


@pytest.mark.parametrize("offset", ["12", "x", "", "1 2", "1 x"])
def test_port_offset_must_be_0_to_9(offset: str) -> None:
    result = run_make("ports", f"PORT_OFFSET={offset}")
    assert result.returncode != 0
    assert "PORT_OFFSET must be a whole number from 0 to 9" in result.stderr


def test_spend_runs_the_report_on_the_local_database_with_the_env_settings(
    fake_repo: Path,
) -> None:
    result = run_make("spend", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"DATABASE_URL={LOCAL_URL}",
        "AI_MODE=replay",
        "AI_MONTHLY_CAP_USD=7",
        "ANTHROPIC_API_KEY=unset",
        "uv run python -m nursing_api.spend",
    ]


@pytest.mark.parametrize("shell_env", [{}, {"AI_MONTHLY_CAP_USD": ""}])
def test_spend_leaves_an_empty_cap_unset(fake_repo: Path, shell_env: dict[str, str]) -> None:
    # `.env.example` ships `AI_MONTHLY_CAP_USD=`; an empty string makes the app's settings invalid.
    (fake_repo / ".env").write_text("AI_MONTHLY_CAP_USD=\n")
    lines = run_make("spend", cwd=fake_repo, extra_env=shell_env).stdout.splitlines()
    assert "AI_MONTHLY_CAP_USD=unset" in lines
    assert "AI_MODE=mock" in lines


@pytest.mark.parametrize(
    ("target", "module"),
    [("migrate", "nursing_core.storage.migrate"), ("seed", "nursing_core.storage.seed")],
)
def test_database_targets_run_on_the_offset_database_with_the_env_password(
    fake_repo: Path, target: str, module: str
) -> None:
    (fake_repo / ".env").write_text("POSTGRES_PASSWORD=not-the-default\n")
    result = run_make(target, "PORT_OFFSET=2", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "DATABASE_URL=postgresql+asyncpg://app:not-the-default@127.0.0.1:55452/app" in lines
    assert lines[-1] == f"uv run python -m {module}"


def test_seed_migrates_first(fake_repo: Path) -> None:
    lines = run_make("seed", cwd=fake_repo).stdout.splitlines()
    assert [line for line in lines if line.startswith("uv ")] == [
        "uv run python -m nursing_core.storage.migrate",
        "uv run python -m nursing_core.storage.seed",
    ]


def test_verify_audit_chain_checks_the_offset_database(fake_repo: Path) -> None:
    result = run_make("verify-audit-chain", "PORT_OFFSET=2", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "DATABASE_URL=postgresql+asyncpg://app:localdev@127.0.0.1:55452/app" in lines
    assert lines[-1] == "uv run python -m nursing_core.storage.audit verify"


def test_verify_audit_chain_passes_a_noted_head_to_expect(fake_repo: Path) -> None:
    head = "12:" + "a" * 64
    lines = run_make("verify-audit-chain", f"EXPECT={head}", cwd=fake_repo).stdout.splitlines()
    assert lines[-1] == f"uv run python -m nursing_core.storage.audit verify --expect {head}"


def test_verify_audit_chain_keeps_an_odd_expect_as_one_word(fake_repo: Path) -> None:
    # The command checks the value; the recipe only hands it over, never to the shell.
    lines = run_make(
        "verify-audit-chain", "EXPECT=1:x'; echo INJECTED", cwd=fake_repo
    ).stdout.splitlines()
    assert "INJECTED" not in lines
    assert (
        lines[-1]
        == "uv run python -m nursing_core.storage.audit verify --expect 1:x'; echo INJECTED"
    )


@pytest.mark.parametrize(
    "target",
    [
        "spend",
        "migrate",
        "seed",
        "verify-audit-chain",
        "evals",
        "evals-gate",
        "eval-sections",
        "eval-retrieval",
        "glossary-import",
    ],
)
def test_database_targets_never_pass_the_api_key(fake_repo: Path, target: str) -> None:
    # Not from .env (the fixture's), and not from a shell that exports one either.
    result = run_make(
        target, cwd=fake_repo, extra_env={"ANTHROPIC_API_KEY": f"sk-ant-{CANARY}-456"}
    )
    assert result.returncode == 0, result.stderr
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()
    assert CANARY not in result.stdout + result.stderr


MCP = "uv run --package nursing-mcp python -m nursing_mcp"


def test_mcp_grant_names_the_person_and_patient_on_the_offset_database(fake_repo: Path) -> None:
    result = run_make("mcp-grant", "AS=SN", "PATIENT=SYN-PH-0012", "PORT_OFFSET=2", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "DATABASE_URL=postgresql+asyncpg://app:localdev@127.0.0.1:55452/app" in lines
    assert lines[-1] == f"{MCP} grant --as SN --patient SYN-PH-0012"


def test_mcp_grant_takes_a_shift_and_hours(fake_repo: Path) -> None:
    lines = run_make(
        "mcp-grant", "AS=SN", "PATIENT=SYN-PH-0012", "SHIFT=10-6", "HOURS=8", cwd=fake_repo
    ).stdout.splitlines()
    assert lines[-1] == f"{MCP} grant --as SN --patient SYN-PH-0012 --shift 10-6 --hours 8"


def test_mcp_grants_and_revoke_run_their_commands(fake_repo: Path) -> None:
    assert run_make("mcp-grants", cwd=fake_repo).stdout.splitlines()[-1] == f"{MCP} grants"
    lines = run_make("mcp-revoke", "ID=abc", cwd=fake_repo).stdout.splitlines()
    assert lines[-1] == f"{MCP} revoke abc"


def test_the_mcp_targets_keep_odd_values_as_one_word(fake_repo: Path) -> None:
    odd = "x'; echo INJECTED"
    for args in (
        ("mcp-grant", f"AS={odd}", "PATIENT=P"),
        ("mcp-grant", "AS=SN", f"PATIENT={odd}"),
        ("mcp-grant", "AS=SN", "PATIENT=P", f"SHIFT={odd}"),
        ("mcp-grant", "AS=SN", "PATIENT=P", f"HOURS={odd}"),
        ("mcp-revoke", f"ID={odd}"),
    ):
        lines = run_make(*args, cwd=fake_repo).stdout.splitlines()
        assert "INJECTED" not in lines, args
        assert odd in lines[-1], args


@pytest.mark.parametrize(
    "args",
    [("mcp-grant",), ("mcp-grant", "AS=SN"), ("mcp-grant", "PATIENT=P"), ("mcp-revoke",)],
)
def test_mcp_grant_and_revoke_say_what_is_missing(fake_repo: Path, args: tuple[str, ...]) -> None:
    result = run_make(*args, cwd=fake_repo)
    assert result.returncode == 2
    assert f"usage: make {args[0]}" in result.stderr
    assert result.stdout == ""  # nothing ran


@pytest.mark.parametrize(
    "args",
    [("mcp-grant", "AS=SN", "PATIENT=P"), ("mcp-grants",), ("mcp-revoke", "ID=abc")],
)
def test_the_mcp_targets_never_pass_the_api_key(fake_repo: Path, args: tuple[str, ...]) -> None:
    result = run_make(*args, cwd=fake_repo, extra_env={"ANTHROPIC_API_KEY": f"sk-ant-{CANARY}-456"})
    assert result.returncode == 0, result.stderr
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()
    assert CANARY not in result.stdout + result.stderr


def test_help_lists_the_database_targets() -> None:
    lines = run_make("help").stdout.splitlines()
    for target in (
        "migrate",
        "seed",
        "spend",
        "verify-audit-chain",
        "mcp-grant",
        "mcp-grants",
        "mcp-revoke",
    ):
        assert any(line.startswith(f"{target} ") for line in lines), target
    spend = next(line for line in lines if line.startswith("spend "))
    assert "this month's AI spend" in spend


@pytest.mark.parametrize(
    "target", ["ports", "help", "spend", "evals", "evals-gate", "eval-sections", "glossary-import"]
)
def test_no_env_value_is_printed(fake_repo: Path, target: str) -> None:
    result = run_make(target, cwd=fake_repo)
    assert result.returncode == 0
    assert CANARY not in result.stdout + result.stderr


def test_environment_port_offset_beats_env_file(fake_repo: Path) -> None:
    result = run_make("ports", cwd=fake_repo, extra_env={"PORT_OFFSET": "1"})
    assert "API_PORT=8010" in result.stdout.splitlines()


def test_environment_ai_mode_beats_env_file(fake_repo: Path) -> None:
    result = run_make("spend", cwd=fake_repo, extra_env={"AI_MODE": "mock"})
    assert "AI_MODE=mock" in result.stdout.splitlines()


def test_help_lists_hooks_and_setup() -> None:
    lines = run_make("help").stdout.splitlines()
    hooks = next(line for line in lines if line.startswith("hooks "))
    assert "pre-commit and pre-push" in hooks
    setup = next(line for line in lines if line.startswith("setup "))
    assert "pnpm store flag" in setup


def test_setup_installs_python_web_tools_and_hooks_in_order() -> None:
    steps = run_make("-n", "setup").stdout.splitlines()
    assert steps[0] == "uv sync --all-packages"
    assert steps[1] == "pnpm -C web install --frozen-lockfile"
    assert steps[2] == "pnpm -C web exec playwright install chromium"
    assert any("install-tools" in step for step in steps[3:])
    assert steps[-1].endswith("pre-commit install")


def test_only_public_check_ci_passes_the_ci_flag() -> None:
    assert run_make("-n", "public-check-ci").stdout.split()[-1] == "--ci"
    assert "--ci" not in run_make("-n", "public-check").stdout


def test_accept_binary_needs_a_file() -> None:
    done = run_make("accept-binary")
    assert done.returncode != 0
    assert "FILE=" in done.stdout + done.stderr


def test_accept_binary_passes_the_file_to_the_script() -> None:
    steps = run_make("-n", "accept-binary", "FILE=web/public/fonts/a b.woff2").stdout
    assert "scripts/reviewed_binaries.py" in steps
    assert "'web/public/fonts/a b.woff2'" in steps


def test_infra_check_runs_the_terraform_check_script() -> None:
    assert run_make("-n", "infra-check").stdout.splitlines() == ["infra/scripts/check.sh"]
    help_line = next(line for line in run_make("help").stdout.splitlines() if "infra-check" in line)
    assert "Terraform" in help_line


def test_check_leaves_out_the_terraform_check() -> None:
    # Its first run downloads several hundred MB of providers, so it is its own target.
    assert "infra/scripts/check.sh" not in run_make("-n", "check").stdout


def test_e2e_mock_runs_the_mock_journeys_on_the_offset_web_port(fake_repo: Path) -> None:
    # The Makefile puts .tools/bin first on PATH, so this pnpm stands in for the real one.
    pnpm = fake_repo / ".tools" / "bin" / "pnpm"
    pnpm.write_text('#!/bin/sh\necho "WEB_PORT=$WEB_PORT pnpm $*"\n')
    pnpm.chmod(0o755)
    result = run_make("e2e-mock", "PORT_OFFSET=1", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    # One command and no `up`: the mock API runs in the browser, so no stack starts.
    assert result.stdout.splitlines() == ["WEB_PORT=5183 pnpm -C web e2e:mock"]


def test_e2e_starts_the_stack_as_a_test_environment(fake_repo: Path) -> None:
    # The journeys make throwaway Google-kind users through the test-only sign-in route, which
    # exists only when APP_ENV=test. `make up` and `make dev` stay dev.
    for tool in ("docker", "pnpm"):
        fake = fake_repo / ".tools" / "bin" / tool
        fake.write_text(f'#!/bin/sh\necho "APP_ENV=${{APP_ENV-unset}} {tool} $*"\n')
        fake.chmod(0o755)
    result = run_make("e2e", "PORT_OFFSET=1", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.startswith("APP_ENV=")]
    assert lines == [
        "APP_ENV=test docker compose up -d --build --wait",
        "APP_ENV=test pnpm -C web e2e",
    ]
    up = run_make("up", cwd=fake_repo).stdout.splitlines()
    assert "APP_ENV=unset docker compose up -d --build --wait" in up


def test_e2e_checks_the_audit_chain_only_after_the_journeys_pass(fake_repo: Path) -> None:
    # The journeys write real audit rows, so the check at the end reads a log the app made.
    for tool, code in (("docker", 0), ("pnpm", 0)):
        fake = fake_repo / ".tools" / "bin" / tool
        fake.write_text(f'#!/bin/sh\necho "{tool} $*"\nexit {code}\n')
        fake.chmod(0o755)
    result = run_make("e2e", "PORT_OFFSET=1", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[-1] == "uv run python -m nursing_core.storage.audit verify"
    assert lines.index("pnpm -C web e2e") < len(lines) - 1
    assert f"DATABASE_URL={DB_1}" in lines
    assert "ANTHROPIC_API_KEY=unset" in lines
    (fake_repo / ".tools" / "bin" / "pnpm").write_text("#!/bin/sh\nexit 1\n")
    failed = run_make("e2e", "PORT_OFFSET=1", cwd=fake_repo)
    assert failed.returncode != 0
    assert uv_lines(failed) == []


RECORD = ["record-replays", "AI_MODE=live"]
RECORD_DRY = "uv run python -m nursing_api.record_replays --dry-run"


def test_record_replays_refuses_unless_ai_mode_is_live(fake_repo: Path) -> None:
    result = run_make_typing(
        "record-replays\n", "record-replays", "APPROVE_USD=1", cwd=fake_repo
    )  # .env says replay
    assert "Error 1" in result.stderr
    assert "record-replays: needs AI_MODE=live; nothing was run" in result.stderr
    assert uv_lines(result) == []


def test_record_replays_without_approval_only_prices_the_drafts(fake_repo: Path) -> None:
    result = run_make(*RECORD, "PORT_OFFSET=1", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    assert uv_lines(result) == [RECORD_DRY]
    lines = result.stdout.splitlines()
    assert "ANTHROPIC_API_KEY=unset" in lines  # pricing needs no key, so it gets none
    assert f"DATABASE_URL={DB_1}" in lines
    assert (
        "record-replays: nothing was sent. To send them: make record-replays"
        " APPROVE_USD=<the amount above> PORT_OFFSET=1"
    ) in lines
    assert KEY not in result.stdout + result.stderr


@pytest.mark.parametrize("typed", ["", "\n", "yes\n", "record-replays \n", "record\n"])
def test_record_replays_sends_nothing_unless_it_is_typed_exactly(
    fake_repo: Path, typed: str
) -> None:
    result = run_make_typing(typed, *RECORD, "APPROVE_USD=0.01", cwd=fake_repo)
    assert "Error 1" in result.stderr
    assert "record-replays: that is not record-replays; nothing was sent" in result.stderr
    assert uv_lines(result) == [RECORD_DRY]


def test_record_replays_sends_with_the_key_after_it_is_typed(fake_repo: Path) -> None:
    send = [*RECORD, "APPROVE_USD=0.01", "PORT_OFFSET=1"]
    password = {"POSTGRES_PASSWORD": "S3CRETpw"}
    result = run_make_typing("record-replays\n", *send, cwd=fake_repo, extra_env=password)
    assert result.returncode == 0, result.stderr
    assert uv_lines(result) == [
        RECORD_DRY,
        "uv run python -m nursing_api.record_replays --approve-usd 0.01",
    ]
    lines = result.stdout.splitlines()
    keys = [line for line in lines if line.startswith("ANTHROPIC_API_KEY=")]
    assert keys == ["ANTHROPIC_API_KEY=unset", f"ANTHROPIC_API_KEY={KEY}"]
    assert "Type record-replays to send them; this costs money: " in result.stderr
    # Neither a dry run of make nor the process list can show the key or the password.
    shown = run_make("-n", *send, cwd=fake_repo, extra_env=password)
    assert "record_replays" in shown.stdout
    assert KEY not in shown.stdout + shown.stderr
    assert "S3CRETpw" not in shown.stdout + shown.stderr


def test_record_replays_stops_when_pricing_fails(fake_repo: Path) -> None:
    (fake_repo / ".tools" / "bin" / "uv").write_text('#!/bin/sh\necho "uv $*"\nexit 1\n')
    result = run_make_typing("record-replays\n", *RECORD, "APPROVE_USD=1", cwd=fake_repo)
    assert result.returncode != 0
    assert uv_lines(result) == [RECORD_DRY]


def test_record_replays_prefers_the_shells_key_to_the_env_files(fake_repo: Path) -> None:
    result = run_make_typing(
        "record-replays\n",
        *RECORD,
        "APPROVE_USD=1",
        cwd=fake_repo,
        extra_env={"ANTHROPIC_API_KEY": f"sk-ant-{CANARY}-456"},
    )
    assert f"ANTHROPIC_API_KEY=sk-ant-{CANARY}-456" in result.stdout.splitlines()


def test_help_says_record_replays_costs_money() -> None:
    line = next(
        row for row in run_make("help").stdout.splitlines() if row.startswith("record-replays")
    )
    assert "calls the live model and costs money" in line


def test_readme_media_runs_the_media_script_and_says_what_it_needs() -> None:
    result = run_make("-n", "readme-media", "PORT_OFFSET=1")
    assert result.returncode == 0, result.stderr
    assert "playwright.readme.config.ts" in result.stdout
    helped = run_make("help").stdout
    line = next(row for row in helped.splitlines() if row.startswith("readme-media"))
    assert "replay" in line
    assert "docs/media" in line


def test_e2e_never_runs_the_media_script() -> None:
    result = run_make("-n", "e2e", "PORT_OFFSET=1")
    assert result.returncode == 0, result.stderr
    assert "readme" not in result.stdout
    config = (ROOT / "web" / "playwright.config.ts").read_text()
    assert "readme/**" in config


def test_every_package_and_the_app_carry_one_version() -> None:
    versions = {
        name: re.search(r'^version = "([^"]+)"', (ROOT / name / "pyproject.toml").read_text(), re.M)
        for name in ("core", "api", "mcp", "evals", "agent-lg")
    }
    found = {name: m.group(1) if m else None for name, m in versions.items()}
    app = re.search(r'version="([^"]+)"', (ROOT / "api/src/nursing_api/app.py").read_text())
    found["app"] = app.group(1) if app else None
    assert len(set(found.values())) == 1, found


# Stands in for scripts/deploy.sh: prints its arguments and what the recipe handed it.
FAKE_DEPLOY = """#!/bin/sh
echo "deploy.sh $*"
echo "DEPLOY_APPROVED=${DEPLOY_APPROVED-unset}"
echo "AWS_PROFILE=${AWS_PROFILE-unset}"
echo "AWS_REGION=${AWS_REGION-unset}"
echo "STATE_BUCKET=${STATE_BUCKET-unset}"
echo "ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY-unset}"
"""
DEPLOY_DROPPED = ("AWS_PROFILE", "AWS_REGION", "STATE_BUCKET", "DEPLOY_APPROVED")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],  # noqa: S607
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def deploy_repo(fake_repo: Path) -> Path:
    """A clean git checkout on main with the Makefile and a stand-in deploy script."""
    script = fake_repo / "scripts" / "deploy.sh"
    script.parent.mkdir()
    script.write_text(FAKE_DEPLOY)
    script.chmod(0o755)
    (fake_repo / ".gitignore").write_text(".env\n.tools/\n")
    _git(fake_repo, "init", "-q", "-b", "main")
    _git(fake_repo, "add", ".")
    _git(fake_repo, "commit", "-q", "-m", "init")
    return fake_repo


def make_deploy(
    repo: Path, typed: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in (*DEPLOY_DROPPED, "MAKEFLAGS", "MAKELEVEL", "ANTHROPIC_API_KEY")
    }
    env.update(extra_env or {})
    return subprocess.run(
        ["make", "-s", "deploy"],  # noqa: S607
        cwd=repo,
        env=env,
        input=typed,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("name", ["demo", "prod"])
def test_deploy_runs_the_script_for_the_typed_environment(deploy_repo: Path, name: str) -> None:
    result = make_deploy(deploy_repo, f"{name}\n", {"STATE_BUCKET": "state-bucket-x"})
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert f"deploy.sh {name}" in lines
    assert "DEPLOY_APPROVED=yes" in lines
    # Allan's `aws login` profile and the stack's region (the global constraints).
    assert "AWS_PROFILE=nursing-ai" in lines
    assert "AWS_REGION=ap-southeast-2" in lines
    assert "STATE_BUCKET=state-bucket-x" in lines


def test_deploy_reads_the_state_bucket_from_env_file_and_keeps_a_shell_profile(
    deploy_repo: Path,
) -> None:
    (deploy_repo / ".env").write_text(f"{FAKE_ENV}STATE_BUCKET=from-env-file\n")
    result = make_deploy(deploy_repo, "demo\n", {"AWS_PROFILE": "other-profile"})
    lines = result.stdout.splitlines()
    assert "STATE_BUCKET=from-env-file" in lines
    assert "AWS_PROFILE=other-profile" in lines


@pytest.mark.parametrize("typed", ["", "\n", "Demo\n", "yes\n", "demo prod\n", "staging\n"])
def test_deploy_runs_nothing_unless_the_name_is_typed_exactly(
    deploy_repo: Path, typed: str
) -> None:
    result = make_deploy(deploy_repo, typed, {"DEPLOY_APPROVED": "yes"})
    assert result.returncode != 0
    assert "deploy.sh" not in result.stdout
    assert "nothing was run" in result.stderr


@pytest.mark.parametrize("change", ["modified", "untracked"])
def test_deploy_refuses_a_dirty_tree(deploy_repo: Path, change: str) -> None:
    # The image is tagged with HEAD's commit: an uncommitted change would ship under a clean name.
    if change == "modified":
        (deploy_repo / "Makefile").write_text((deploy_repo / "Makefile").read_text() + "\n")
    else:
        (deploy_repo / "stray.txt").write_text("x\n")
    result = make_deploy(deploy_repo, "demo\n")
    assert result.returncode != 0
    assert "deploy.sh" not in result.stdout
    assert "commit" in result.stderr
    assert "nothing was run" in result.stderr


def test_deploy_runs_from_main_only(deploy_repo: Path) -> None:
    _git(deploy_repo, "switch", "-q", "-c", "feature")
    result = make_deploy(deploy_repo, "demo\n")
    assert result.returncode != 0
    assert "deploy.sh" not in result.stdout
    assert "main" in result.stderr


def test_deploy_never_passes_the_api_key(deploy_repo: Path) -> None:
    result = make_deploy(deploy_repo, "demo\n", {"ANTHROPIC_API_KEY": f"sk-ant-{CANARY}-789"})
    assert result.returncode == 0, result.stderr
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()
    assert CANARY not in result.stdout + result.stderr


def test_help_says_deploy_costs_money() -> None:
    lines = run_make("help").stdout.splitlines()
    deploy = next(line for line in lines if line.startswith("deploy "))
    assert "costs money" in deploy


# --- The eval targets -----------------------------------------------------------------------

DEFAULT_EVAL = "--model claude-haiku-5-5 --prompt fdar-v1 --glossary none"
KEY = f"sk-ant-{CANARY}-123"  # the fixture's .env value
DB_1 = "postgresql+asyncpg://app:localdev@127.0.0.1:55442/app"  # PORT_OFFSET=1
MODEL_DIR = f"{os.environ['HOME']}/.cache/nursing-ai-models/intfloat--multilingual-e5-small"


def uv_lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in result.stdout.splitlines() if line.startswith("uv ")]


def run_make_typing(
    typed: str, *args: str, cwd: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return run_make(*args, cwd=cwd, extra_env=extra_env, typed=typed)


def test_evals_replays_one_arm_without_the_key(fake_repo: Path) -> None:
    result = run_make("evals", cwd=fake_repo, extra_env={"ANTHROPIC_API_KEY": KEY})
    assert result.returncode == 0, result.stderr
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()
    assert uv_lines(result) == [
        f"uv run python -m nursing_evals run --provider replay {DEFAULT_EVAL} --out evals/replays"
    ]


def test_evals_takes_other_flags_from_eval(fake_repo: Path) -> None:
    result = run_make("evals", "EVAL=--model claude-opus-5-5 --glossary whole", cwd=fake_repo)
    assert uv_lines(result) == [
        "uv run python -m nursing_evals run --provider replay"
        " --model claude-opus-5-5 --glossary whole --out evals/replays"
    ]


def test_replay_results_are_never_committed() -> None:
    assert "evals/replays/" in (ROOT / ".gitignore").read_text().splitlines()


@pytest.mark.parametrize(
    ("name", "ignored"),
    [("SB-01-r1.partial-ab12", True), ("SB-01-r1.old-ab12", True), ("SB-01-r1", False)],
)
def test_only_a_finished_handoff_recording_can_be_committed(name: str, ignored: bool) -> None:
    path = f"evals/handoff_recordings/arm/{name}/turn-1.json"
    git = ["git", "check-ignore", "-q", path]
    assert (subprocess.run(git, cwd=ROOT, check=False).returncode == 0) is ignored  # noqa: S603


def test_evals_gate_refuses_an_empty_baseline_and_never_gets_the_key(fake_repo: Path) -> None:
    result = run_make("evals-gate", cwd=fake_repo, extra_env={"ANTHROPIC_API_KEY": KEY})
    assert uv_lines(result) == ["uv run python -m nursing_evals gate"]
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()


def test_eval_sections_passes_results_and_write_only_when_given(fake_repo: Path) -> None:
    plain = run_make("eval-sections", cwd=fake_repo)
    assert uv_lines(plain) == ["uv run python -m nursing_evals.sections"]
    full = run_make("eval-sections", "RESULTS=evals/results/a b.json", "WRITE=1", cwd=fake_repo)
    assert uv_lines(full) == [
        "uv run python -m nursing_evals.sections --results evals/results/a b.json"
        " --write docs/evals/sections.md"
    ]
    # Quoted for the shell, so a path with a space stays one argument.
    dry = run_make("-n", "eval-sections", "RESULTS=evals/results/a b.json", cwd=fake_repo)
    assert "--results 'evals/results/a b.json'" in dry.stdout


def test_eval_sections_by_default_keeps_the_runs_the_published_page_was_made_from(
    fake_repo: Path,
) -> None:
    """Rewriting the page must never drop its Claude rows: with no RESULTS, the runs are read from
    the page's own "Generated by" line."""
    pages = fake_repo / "docs" / "evals"
    pages.mkdir(parents=True)
    runs = [
        "evals/results/a-haiku.json",
        "evals/results/b-sonnet.json",
        "evals/results/c-opus.json",
    ]
    flags = " ".join(f"--results {r}" for r in runs)
    (pages / "sections.md").write_text(
        f"# Section labels\n\nGenerated by `python -m nursing_evals.sections {flags} "
        "--write docs/evals/sections.md`; edits are overwritten.\n"
    )
    for extra in ([], ["WRITE=1"]):
        result = run_make("eval-sections", *extra, cwd=fake_repo)
        assert result.returncode == 0, result.stderr
        tail = " --write docs/evals/sections.md" if extra else ""
        assert uv_lines(result) == [f"uv run python -m nursing_evals.sections {flags}{tail}"]
    # RESULTS= still overrides the page's list
    over = run_make("eval-sections", "RESULTS=evals/results/x.json", cwd=fake_repo)
    assert uv_lines(over) == [
        "uv run python -m nursing_evals.sections --results evals/results/x.json"
    ]


def test_eval_report_reads_the_run_ids_from_results_json_in_its_order(fake_repo: Path) -> None:
    pages = fake_repo / "docs" / "evals"
    pages.mkdir(parents=True)
    ids = ["20261209T1-b", "20261209T0-a", "20261209T2-c"]
    runs = ",\n".join(f'    {{"run_id": "{i}", "metrics": {{}}}}' for i in ids)
    (pages / "results.json").write_text(
        f'{{\n  "schema_version": 1,\n  "runs": [\n{runs}\n  ]\n}}\n'
    )
    result = run_make("eval-report", cwd=fake_repo, extra_env={"ANTHROPIC_API_KEY": KEY})
    assert result.returncode == 0, result.stderr
    files = " ".join(f"evals/results/{i}.json" for i in ids)
    assert uv_lines(result) == [
        f"uv run python -m nursing_evals report {files}"
        " --out docs/evals/report.md --json docs/evals/results.json"
    ]
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()


def test_eval_report_refuses_when_results_json_lists_no_run(fake_repo: Path) -> None:
    result = run_make("eval-report", cwd=fake_repo)  # there is no docs/evals/results.json
    assert result.returncode != 0
    assert uv_lines(result) == []


def test_eval_retrieval_uses_the_local_database_and_the_default_cache(fake_repo: Path) -> None:
    result = run_make("eval-retrieval", "PORT_OFFSET=1", cwd=fake_repo)
    home = os.environ["HOME"]
    assert uv_lines(result) == [
        f"uv run python -m nursing_core.glossary.evaluate --database-url {DB_1}"
        f" --cache-dir {home}/.cache/nursing-ai-models/intfloat--multilingual-e5-small"
    ]
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()


def test_eval_retrieval_takes_the_cache_from_embedding_cache_dir(fake_repo: Path) -> None:
    result = run_make("eval-retrieval", cwd=fake_repo, extra_env={"EMBEDDING_CACHE_DIR": "/m/c"})
    assert uv_lines(result)[0].endswith("--cache-dir /m/c")


def test_glossary_import_gets_the_database_and_the_model_folder(fake_repo: Path) -> None:
    env = {"EMBEDDING_CACHE_DIR": "/m/c"}
    result = run_make("glossary-import", cwd=fake_repo, extra_env=env)
    assert result.returncode == 0, result.stderr
    assert uv_lines(result) == ["uv run python -m nursing_api.glossary_import"]
    assert f"DATABASE_URL={LOCAL_URL}" in result.stdout.splitlines()
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()
    echoed = run_make("-n", "glossary-import", cwd=fake_repo, extra_env=env)
    assert "EMBEDDING_CACHE_DIR='/m/c'" in echoed.stdout


def test_glossary_import_defaults_the_model_folder(fake_repo: Path) -> None:
    echoed = run_make(
        "-n", "glossary-import", cwd=fake_repo, extra_env={"EMBEDDING_CACHE_DIR": ""}
    ).stdout
    home = os.environ["HOME"]
    assert f"{home}/.cache/nursing-ai-models/intfloat--multilingual-e5-small" in echoed


def test_help_lists_the_eval_targets_and_what_they_cost() -> None:
    rows = {line.split()[0]: line for line in run_make("help").stdout.splitlines()}
    for target in (
        "evals",
        "evals-gate",
        "evals-live",
        "evals-resume",
        "handoffs-live",
        "eval-sections",
        "eval-report",
        "eval-retrieval",
        "glossary-import",
    ):
        assert target in rows, target
    assert "docs/evals/report.md" in rows["eval-report"]
    assert "evals/baseline.json" in rows["evals-gate"]
    assert "evals/handoff-baseline.json" in rows["evals-gate"]
    assert "costs money" in rows["evals-live"]
    assert "AI_MODE=live" in rows["evals-live"]
    assert "costs money" in rows["handoffs-live"]
    assert "AI_MODE=live" in rows["handoffs-live"]
    # It only reads and records batches already sent; it never sends one, and sends no judge.
    assert "never sends a batch" in rows["evals-resume"]
    assert "no judge" in rows["evals-resume"]
    assert "may send" not in rows["evals-resume"]
    assert "make up" in rows["eval-retrieval"]
    assert "docs/evals/retrieval.md" in rows["eval-retrieval"]


LIVE = ["evals-live", "RUN=haiku-1", f"EVAL={DEFAULT_EVAL} --batch", "AI_MODE=live"]


def test_evals_live_refuses_unless_ai_mode_is_live(fake_repo: Path) -> None:
    result = run_make("evals-live", "RUN=r", "EVAL=--batch", cwd=fake_repo)  # .env says replay
    assert "Error 1" in result.stderr  # the recipe's exit 1 (make itself exits 2)
    assert "evals-live: needs AI_MODE=live; nothing was run" in result.stderr
    assert uv_lines(result) == []


@pytest.mark.parametrize("missing", ["RUN", "EVAL"])
def test_evals_live_needs_a_run_name_and_flags(fake_repo: Path, missing: str) -> None:
    args = [a for a in LIVE if not a.startswith(f"{missing}=")]
    result = run_make(*args, cwd=fake_repo)
    assert "Error 2" in result.stderr  # the recipe's exit 2
    assert "usage: make evals-live RUN=" in result.stderr
    assert uv_lines(result) == []
    assert KEY not in result.stdout + result.stderr


def test_evals_live_without_approval_prints_the_dry_run_and_sends_nothing(
    fake_repo: Path,
) -> None:
    result = run_make(*LIVE, "PORT_OFFSET=1", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    assert uv_lines(result) == [
        f"uv run python -m nursing_evals run --provider anthropic {DEFAULT_EVAL} --batch"
        f" --dry-run --embedding-cache-dir {MODEL_DIR}"
    ]
    assert f"EVAL_GLOSSARY_DATABASE_URL={DB_1}" in result.stdout.splitlines()
    # The dry run needs no key, so it gets none.
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()
    assert "nothing was sent" in result.stdout
    assert "APPROVE_USD=" in result.stdout
    assert KEY not in result.stdout + result.stderr


def test_evals_live_sends_only_after_the_runs_name_is_typed(fake_repo: Path) -> None:
    result = run_make_typing("haiku-1\n", *LIVE, "APPROVE_USD=0.12", "PORT_OFFSET=1", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    calls = uv_lines(result)
    assert len(calls) == 2
    assert "--dry-run" in calls[0]
    assert "--approve-usd" not in calls[0]
    assert "--approve-usd 0.12" in calls[1]
    assert "--label=haiku-1 " in calls[1]  # the typed name is kept with the results
    assert "--label" not in calls[0]
    assert "--dry-run" not in calls[1]
    searched = f"EVAL_GLOSSARY_DATABASE_URL={DB_1}"
    assert result.stdout.splitlines().count(searched) == 2  # the dry run and the live run
    assert "--database-url" not in "\n".join(calls)
    assert calls[1].endswith(f"--embedding-cache-dir {MODEL_DIR}")
    assert calls[0].endswith(f"--embedding-cache-dir {MODEL_DIR}")
    # The key reaches the live step through its environment only, never the command line.
    keys = [line for line in result.stdout.splitlines() if line.startswith("ANTHROPIC_API_KEY=")]
    assert keys == ["ANTHROPIC_API_KEY=unset", f"ANTHROPIC_API_KEY={KEY}"]
    assert "Type the run's name (haiku-1) to send it; this costs money: " in result.stderr
    assert KEY not in "\n".join(calls)
    dry = run_make("-n", *LIVE, "APPROVE_USD=0.12", cwd=fake_repo)
    assert KEY not in dry.stdout + dry.stderr


@pytest.mark.parametrize("typed", ["", "\n", "haiku\n", "haiku-1 \n", "yes\n"])
def test_evals_live_sends_nothing_unless_the_name_is_typed_exactly(
    fake_repo: Path, typed: str
) -> None:
    result = run_make_typing(typed, *LIVE, "APPROVE_USD=0.12", cwd=fake_repo)
    assert "Error 1" in result.stderr
    assert "evals-live: that is not the run's name; nothing was sent" in result.stderr
    assert len(uv_lines(result)) == 1
    assert "--dry-run" in uv_lines(result)[0]


def test_evals_live_stops_with_the_dry_runs_exit_code(fake_repo: Path) -> None:
    uv = fake_repo / ".tools" / "bin" / "uv"
    uv.write_text('#!/bin/sh\necho "uv $*"\nexit 3\n')
    result = run_make_typing("haiku-1\n", *LIVE, "APPROVE_USD=0.12", cwd=fake_repo)
    assert result.returncode != 0
    assert len(uv_lines(result)) == 1


@pytest.mark.parametrize("target", ["evals-live", "handoffs-live"])
@pytest.mark.parametrize("flag", ["--label mine", "--label=mine", "--lab mine"])
def test_a_label_already_in_eval_is_never_given_twice(
    fake_repo: Path, target: str, flag: str
) -> None:
    result = run_make_typing(
        "r-1\n", target, "RUN=r-1", f"EVAL=--repeats 1 {flag}", "AI_MODE=live",
        "APPROVE_USD=1", cwd=fake_repo,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    live = uv_lines(result)[1]
    assert flag in live
    assert live.count("--lab") == 1
    assert "r-1" not in live


@pytest.mark.parametrize("target", ["evals-live", "handoffs-live"])
@pytest.mark.parametrize("run", ["it's", "x'; echo PWNED; '", "a b", "-n"])
def test_an_odd_run_name_is_one_label(fake_repo: Path, target: str, run: str) -> None:
    uv = fake_repo / ".tools" / "bin" / "uv"
    uv.write_text("#!/bin/sh\nprintf 'word[%s]\\n' \"$@\"\n")
    result = run_make_typing(
        f"{run}\n", target, f"RUN={run}", "EVAL=--repeats 1", "AI_MODE=live", "APPROVE_USD=1",
        cwd=fake_repo,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    words = result.stdout.splitlines()
    assert words.count(f"word[--label={run}]") == 1
    assert "PWNED" not in result.stdout.replace(run, "")


HANDOFF_EVAL = "--arm hand --repeats 3"
HANDOFFS_LIVE = ["handoffs-live", "RUN=hand-1", f"EVAL={HANDOFF_EVAL}", "AI_MODE=live"]


def test_handoffs_live_refuses_unless_live_and_named(fake_repo: Path) -> None:
    cold = run_make("handoffs-live", "RUN=r", "EVAL=--arm hand", cwd=fake_repo)  # .env: replay
    assert "Error 1" in cold.stderr
    assert "handoffs-live: needs AI_MODE=live; nothing was run" in cold.stderr
    for missing in ("RUN", "EVAL"):
        args = [a for a in HANDOFFS_LIVE if not a.startswith(f"{missing}=")]
        bare = run_make(*args, cwd=fake_repo)
        assert "Error 2" in bare.stderr
        assert "usage: make handoffs-live RUN=" in bare.stderr
        assert uv_lines(bare) == []
    assert uv_lines(cold) == []


def test_handoffs_live_without_approval_prints_the_dry_run_and_sends_nothing(
    fake_repo: Path,
) -> None:
    result = run_make(*HANDOFFS_LIVE, "PORT_OFFSET=1", cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    assert uv_lines(result) == [
        f"uv run python -m nursing_evals handoffs --live {HANDOFF_EVAL} --dry-run"
    ]
    assert "ANTHROPIC_API_KEY=unset" in result.stdout.splitlines()
    assert "handoffs-live: nothing was sent. To send it: make handoffs-live RUN=hand-1" in (
        result.stdout
    )
    assert KEY not in result.stdout + result.stderr


def test_handoffs_live_sends_only_after_the_runs_name_is_typed(fake_repo: Path) -> None:
    send = [*HANDOFFS_LIVE, "APPROVE_USD=0.08", "PORT_OFFSET=1"]
    for typed in ("", "yes\n", "hand-1 \n"):
        refused = run_make_typing(typed, *send, cwd=fake_repo)
        assert "handoffs-live: that is not the run's name; nothing was sent" in refused.stderr
        assert len(uv_lines(refused)) == 1
    result = run_make_typing("hand-1\n", *send, cwd=fake_repo)
    assert result.returncode == 0, result.stderr
    assert uv_lines(result) == [
        f"uv run python -m nursing_evals handoffs --live {HANDOFF_EVAL} --dry-run",
        f"uv run python -m nursing_evals handoffs --live {HANDOFF_EVAL}"
        " --label=hand-1 --approve-usd 0.08",
    ]
    lines = result.stdout.splitlines()
    assert lines.count(f"DATABASE_URL={DB_1}") == 2  # the usage ledger
    keys = [line for line in lines if line.startswith("ANTHROPIC_API_KEY=")]
    assert keys == ["ANTHROPIC_API_KEY=unset", f"ANTHROPIC_API_KEY={KEY}"]


def test_evals_resume_runs_with_the_key_and_the_local_database(fake_repo: Path) -> None:
    result = run_make(
        "evals-resume", "RUN_ID=abc123", "AI_MODE=live", "PORT_OFFSET=1", cwd=fake_repo
    )
    assert result.returncode == 0, result.stderr
    assert uv_lines(result) == [
        f"uv run python -m nursing_evals resume abc123 --embedding-cache-dir {MODEL_DIR}"
    ]
    assert f"DATABASE_URL={DB_1}" in result.stdout.splitlines()  # the usage ledger
    assert f"EVAL_GLOSSARY_DATABASE_URL={DB_1}" in result.stdout.splitlines()
    assert f"ANTHROPIC_API_KEY={KEY}" in result.stdout.splitlines()


@pytest.mark.parametrize(
    "args",
    [
        [*LIVE, "APPROVE_USD=0.12"],
        [*HANDOFFS_LIVE, "APPROVE_USD=0.08"],
        ["evals-resume", "RUN_ID=x", "AI_MODE=live"],
    ],
)
def test_the_live_targets_never_write_the_database_password(
    fake_repo: Path, args: list[str]
) -> None:
    password = {"POSTGRES_PASSWORD": "S3CRETpw"}
    shown = run_make("-n", *args, cwd=fake_repo, extra_env=password)
    assert "nursing_evals" in shown.stdout
    assert "S3CRETpw" not in shown.stdout + shown.stderr


def test_the_glossary_search_cannot_be_pointed_at_another_database(fake_repo: Path) -> None:
    other = "EVAL_GLOSSARY_DATABASE_URL=postgresql+asyncpg://elsewhere/app"
    result = run_make(
        "evals-resume", "RUN_ID=x", "AI_MODE=live", "PORT_OFFSET=1", other, cwd=fake_repo
    )
    assert f"EVAL_GLOSSARY_DATABASE_URL={DB_1}" in result.stdout.splitlines()
    assert "elsewhere" not in result.stdout


def test_evals_resume_refuses_unless_live_and_needs_a_run_id(fake_repo: Path) -> None:
    cold = run_make("evals-resume", "RUN_ID=abc123", cwd=fake_repo)
    assert "Error 1" in cold.stderr
    assert "evals-resume: needs AI_MODE=live; nothing was run" in cold.stderr
    bare = run_make("evals-resume", "AI_MODE=live", cwd=fake_repo)
    assert "Error 2" in bare.stderr
    assert "usage: make evals-resume RUN_ID=" in bare.stderr
    assert uv_lines(cold) == uv_lines(bare) == []


def test_ai_mode_from_the_environment_or_env_file_also_unlocks_live(fake_repo: Path) -> None:
    from_env = run_make("evals-resume", "RUN_ID=x", cwd=fake_repo, extra_env={"AI_MODE": "live"})
    assert from_env.returncode == 0, from_env.stderr
    (fake_repo / ".env").write_text(FAKE_ENV.replace("AI_MODE=replay", "AI_MODE=live"))
    from_file = run_make("evals-resume", "RUN_ID=x", cwd=fake_repo)
    assert from_file.returncode == 0, from_file.stderr


@pytest.mark.parametrize("target", ["eval-retrieval", "glossary-import"])
def test_the_shells_model_folder_beats_the_env_files(fake_repo: Path, target: str) -> None:
    # `.env.example` ships `EMBEDDING_CACHE_DIR=`; a shell value must still win over it.
    for env_line in ("EMBEDDING_CACHE_DIR=\n", "EMBEDDING_CACHE_DIR=/from/env/file\n"):
        (fake_repo / ".env").write_text(FAKE_ENV + env_line)
        echoed = run_make("-n", target, cwd=fake_repo, extra_env={"EMBEDDING_CACHE_DIR": "/m/c"})
        assert "/m/c" in echoed.stdout
        assert "/from/env" not in echoed.stdout


def test_the_live_targets_pass_the_model_folder_from_the_environment(fake_repo: Path) -> None:
    result = run_make(
        "evals-resume",
        "RUN_ID=x",
        "AI_MODE=live",
        cwd=fake_repo,
        extra_env={"EMBEDDING_CACHE_DIR": "/m/c"},
    )
    assert uv_lines(result)[0].endswith("--embedding-cache-dir /m/c")


def test_the_environments_ai_mode_beats_the_env_files_and_is_refused_unless_live(
    fake_repo: Path,
) -> None:
    (fake_repo / ".env").write_text(FAKE_ENV.replace("AI_MODE=replay", "AI_MODE=live"))
    result = run_make(
        "evals-live", "RUN=r", "EVAL=--batch", cwd=fake_repo, extra_env={"AI_MODE": "mock"}
    )
    assert "evals-live: needs AI_MODE=live; nothing was run" in result.stderr
    assert uv_lines(result) == []


@pytest.mark.parametrize("run", ["it's", "x'; echo PWNED; '", "a b"])
def test_the_send_hint_keeps_odd_run_names_and_flags_as_text(fake_repo: Path, run: str) -> None:
    result = run_make(
        "evals-live", f"RUN={run}", "EVAL=--batch --cases 'x'", "AI_MODE=live", "PORT_OFFSET=1",
        cwd=fake_repo,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    assert "PWNED" not in result.stdout.replace(run, "")
    hint = next(line for line in result.stdout.splitlines() if "nothing was sent" in line)
    assert f"RUN={run} " in hint
    assert "APPROVE_USD=<the amount above> PORT_OFFSET=1" in hint
    assert len(uv_lines(result)) == 1


def test_an_odd_ai_mode_runs_nothing(fake_repo: Path) -> None:
    result = run_make("evals-resume", "RUN_ID=x", "AI_MODE=`echo PWNED > pwned`", cwd=fake_repo)
    assert "needs AI_MODE=live" in result.stderr
    assert not (fake_repo / "pwned").exists()
