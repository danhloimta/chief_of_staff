#!/usr/bin/env python3
"""Prepare and diagnose the ClassHub Engineering Chief of Staff workflow."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import taskctl


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPOSITORY = Path("/Users/danhloi/work/classhub")
DEFAULT_RUNTIME = ROOT / ".runtime" / "classhub"
DEFAULT_MONITOR_RUNTIME = ROOT / ".runtime" / "monitors"
CLASSHUB_PROFILE = ROOT / "herdr-orchestrator" / "projects" / "classhub.md"
DEFAULT_MODEL_ROUTING = ROOT / "config" / "model-routing.json"
SUPPORTED_MODEL_SLUGS = {
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
}
SUPPORTED_REASONING_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
SUPPORTED_SANDBOX_MODES = {"read-only", "workspace-write", "danger-full-access"}
SUPPORTED_APPROVAL_POLICIES = {"untrusted", "on-request", "never"}
PROTECTED_PATTERNS = (
    ".env",
    ".env.*",
    "AGENTS.md",
    ".agent/**",
    ".codex/**",
    ".github/**",
    "harness.db",
    "harness/**",
    "bin/**",
    "composer.json",
    "composer.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "vendor/**",
    "node_modules/**",
)


class ChiefError(RuntimeError):
    """Raised when a Chief workflow command cannot proceed safely."""


def load_model_routing(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ChiefError(f"model routing config not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ChiefError(
            f"invalid model routing JSON in {path}: line {exc.lineno}: {exc.msg}"
        ) from exc

    if not isinstance(value, dict):
        raise ChiefError("model routing config must be a JSON object")
    expected = {"schema_version", "profiles", "roles"}
    if set(value) != expected:
        raise ChiefError(
            "model routing config must contain only schema_version, profiles, and roles"
        )
    if value["schema_version"] != 1:
        raise ChiefError("model routing schema_version must be 1")
    profiles = value["profiles"]
    roles = value["roles"]
    if not isinstance(profiles, dict) or not profiles:
        raise ChiefError("model routing profiles must be a non-empty object")
    if not isinstance(roles, dict) or not roles:
        raise ChiefError("model routing roles must be a non-empty object")

    normalized_profiles: dict[str, dict[str, str]] = {}
    for name, profile in profiles.items():
        if not isinstance(name, str) or not name:
            raise ChiefError("model profile names must be non-empty strings")
        allowed_profile_keys = {"model", "effort", "sandbox", "approval_policy"}
        if (
            not isinstance(profile, dict)
            or not {"model", "effort"}.issubset(profile)
            or not set(profile).issubset(allowed_profile_keys)
        ):
            raise ChiefError(
                f"model profile {name!r} must contain model and effort, with "
                "optional sandbox and approval_policy"
            )
        model = profile.get("model")
        effort = profile.get("effort")
        if model not in SUPPORTED_MODEL_SLUGS:
            raise ChiefError(f"model profile {name!r} has unsupported model: {model!r}")
        if effort not in SUPPORTED_REASONING_EFFORTS:
            raise ChiefError(f"model profile {name!r} has unsupported effort: {effort!r}")
        sandbox = profile.get("sandbox")
        approval_policy = profile.get("approval_policy")
        if sandbox is not None and sandbox not in SUPPORTED_SANDBOX_MODES:
            raise ChiefError(
                f"model profile {name!r} has unsupported sandbox: {sandbox!r}"
            )
        if approval_policy is not None and approval_policy not in SUPPORTED_APPROVAL_POLICIES:
            raise ChiefError(
                f"model profile {name!r} has unsupported approval policy: {approval_policy!r}"
            )
        normalized_profiles[name] = {"model": model, "effort": effort}
        if sandbox is not None:
            normalized_profiles[name]["sandbox"] = sandbox
        if approval_policy is not None:
            normalized_profiles[name]["approval_policy"] = approval_policy

    normalized_roles: dict[str, str] = {}
    for role, profile_name in roles.items():
        if not isinstance(role, str) or not role:
            raise ChiefError("role names must be non-empty strings")
        if not isinstance(profile_name, str) or profile_name not in normalized_profiles:
            raise ChiefError(
                f"role {role!r} must reference an existing model profile"
            )
        normalized_roles[role] = profile_name
    if "chief" not in normalized_roles:
        raise ChiefError("model routing must define the chief role")
    return {"profiles": normalized_profiles, "roles": normalized_roles}


def resolve_model_profile(path: Path, role: str) -> dict[str, str]:
    routing = load_model_routing(path)
    profile_name = routing["roles"].get(role)
    if not profile_name:
        available = ", ".join(sorted(routing["roles"]))
        raise ChiefError(f"no model route for role {role!r}; available roles: {available}")
    profile = routing["profiles"][profile_name]
    resolved = {
        "role": role,
        "profile": profile_name,
        "model": profile["model"],
        "effort": profile["effort"],
    }
    for key in ("sandbox", "approval_policy"):
        if key in profile:
            resolved[key] = profile[key]
    return resolved


def codex_launch_command(profile: dict[str, str]) -> list[str]:
    command = [
        "codex",
        "-m",
        profile["model"],
        "-c",
        f'model_reasoning_effort="{profile["effort"]}"',
    ]
    if "sandbox" in profile:
        command.extend(["--sandbox", profile["sandbox"]])
    if "approval_policy" in profile:
        command.extend(["--ask-for-approval", profile["approval_policy"]])
    return command


def herdr_worker_launch_command(
    *,
    herdr: str,
    name: str,
    cwd: Path,
    workspace: str | None,
    split: str,
    profile: dict[str, str],
) -> list[str]:
    command = [
        herdr,
        "agent",
        "start",
        name,
        "--cwd",
        str(cwd),
        "--split",
        split,
        "--no-focus",
    ]
    if workspace:
        command.extend(["--workspace", workspace])
    command.extend(["--", *codex_launch_command(profile)])
    return command


def run_command(command: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def live_herdr_preflight(herdr: str) -> dict[str, str]:
    if os.environ.get("HERDR_ENV") != "1":
        raise ChiefError("live Herdr control requires a Herdr-managed pane (HERDR_ENV=1)")
    results: dict[str, str] = {}
    for name, command in (
        ("version", [herdr, "--version"]),
        ("status", [herdr, "status", "--json"]),
        ("help", [herdr, "--help"]),
    ):
        result = run_command(command)
        detail = result.stdout.strip() or result.stderr.strip()
        if result.returncode:
            raise ChiefError(f"Herdr {name} preflight failed: {detail}")
        results[name] = detail
    return results


def herdr_attention_wait_commands(
    herdr: str,
    panes: list[str],
    terminal_status: str,
    timeout_ms: int,
) -> list[tuple[str, str, list[str]]]:
    return [
        (
            pane,
            status,
            [
                herdr,
                "wait",
                "agent-status",
                pane,
                "--status",
                status,
                "--timeout",
                str(timeout_ms),
            ],
        )
        for pane in panes
        for status in ("blocked", terminal_status)
    ]


def wait_for_agent_attention(
    *,
    herdr: str,
    panes: list[str],
    terminal_status: str,
    timeout_ms: int,
) -> dict[str, Any]:
    commands = herdr_attention_wait_commands(
        herdr, panes, terminal_status, timeout_ms
    )
    processes: list[tuple[str, str, subprocess.Popen[str]]] = []
    try:
        for pane, status, command in commands:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            processes.append((pane, status, process))

        winner: tuple[str, str, subprocess.Popen[str]] | None = None
        while winner is None:
            # A blocked question takes precedence if blocked and completion are
            # observed in the same scheduling tick.
            for expected_status in ("blocked", terminal_status):
                for item in processes:
                    pane, status, process = item
                    if status == expected_status and process.poll() == 0:
                        winner = item
                        break
                if winner is not None:
                    break
            if winner is not None:
                break
            if all(process.poll() is not None for _, _, process in processes):
                details = []
                for pane, status, process in processes:
                    stdout, stderr = process.communicate()
                    details.append(
                        f"{pane}:{status} exit={process.returncode} "
                        f"{(stderr or stdout).strip()}"
                    )
                raise ChiefError(
                    "all Herdr attention waits ended without an event: "
                    + "; ".join(details)
                )
            time.sleep(0.05)

        pane, status, winning_process = winner
        stdout, stderr = winning_process.communicate()
        return {
            "pane": pane,
            "event": status,
            "wait_output": (stdout or stderr).strip(),
        }
    finally:
        for _, _, process in processes:
            if process.poll() is None:
                process.terminate()
        for _, _, process in processes:
            if process.poll() is None:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def monitor_wake_message(event: dict[str, Any]) -> str:
    return (
        "HERDR ATTENTION EVENT. Resume orchestration now; do not wait for a user "
        f"reminder. Managed pane {event['pane']} reached {event['event']}. "
        "Read its current semantic state and transcript. If blocked, resolve the "
        "question within established authority or ask the user only when required. "
        "If completed, inspect the handoff and repository evidence, run Root "
        "verification, correct or integrate as required, and arm a new background "
        "monitor for every managed pane that remains working. Do not report task "
        "completion until the integrated acceptance gate passes."
    )


def write_monitor_state(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def run_background_monitor(args: argparse.Namespace) -> None:
    state_path = Path(args.state).resolve()
    state = {
        "monitor_id": args.monitor_id,
        "chief_pane": args.chief_pane,
        "worker_panes": args.pane,
        "status": "starting",
        "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    write_monitor_state(state_path, state)
    try:
        live_herdr_preflight(args.herdr)
        state["status"] = "watching"
        write_monitor_state(state_path, state)
        event = wait_for_agent_attention(
            herdr=args.herdr,
            panes=args.pane,
            terminal_status=args.terminal_status,
            timeout_ms=args.timeout_ms,
        )
        state.update({"status": "waking_chief", "event": event})
        write_monitor_state(state_path, state)
        wake = run_command(
            [args.herdr, "pane", "run", args.chief_pane, monitor_wake_message(event)]
        )
        if wake.returncode:
            detail = wake.stderr.strip() or wake.stdout.strip()
            raise ChiefError(f"cannot wake Chief pane {args.chief_pane}: {detail}")
        state.update(
            {
                "status": "delivered",
                "delivered_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "delivery": wake.stdout.strip() or wake.stderr.strip(),
            }
        )
        write_monitor_state(state_path, state)
    except Exception as exc:
        state.update(
            {
                "status": "failed",
                "failed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "error": str(exc),
            }
        )
        write_monitor_state(state_path, state)
        raise


def check(name: str, ok: bool, detail: str, *, required: bool = True) -> dict[str, Any]:
    return {"name": name, "ok": ok, "required": required, "detail": detail}


def doctor(repository: Path, live: bool) -> tuple[list[dict[str, Any]], bool]:
    checks: list[dict[str, Any]] = []
    herdr = shutil.which("herdr")
    checks.append(check("herdr_binary", bool(herdr), herdr or "not found"))
    checks.append(check("repository", repository.is_dir(), str(repository)))

    git_result = run_command(["git", "-C", str(repository), "rev-parse", "--show-toplevel"])
    git_ok = git_result.returncode == 0 and Path(git_result.stdout.strip()).resolve() == repository.resolve()
    checks.append(
        check(
            "git_root",
            git_ok,
            git_result.stdout.strip() or git_result.stderr.strip() or str(repository),
        )
    )
    checks.append(check("classhub_policy", (repository / "AGENTS.md").is_file(), str(repository / "AGENTS.md")))
    harness = repository / "bin" / "harness"
    checks.append(check("classhub_harness", harness.is_file() and os.access(harness, os.X_OK), str(harness)))
    safe_test = repository / "bin" / "test-safe"
    checks.append(check("safe_test_runner", safe_test.is_file() and os.access(safe_test, os.X_OK), str(safe_test)))
    checks.append(check("chief_policy", (ROOT / "AGENTS.md").is_file(), str(ROOT / "AGENTS.md")))
    checks.append(check("classhub_profile", CLASSHUB_PROFILE.is_file(), str(CLASSHUB_PROFILE)))

    managed = os.environ.get("HERDR_ENV") == "1"
    checks.append(
        check(
            "herdr_managed_pane",
            managed,
            "HERDR_ENV=1" if managed else "HERDR_ENV is not 1",
            required=live,
        )
    )

    if live:
        if not managed:
            raise ChiefError("live preflight requires a Herdr-managed pane (HERDR_ENV=1)")
        if not herdr:
            raise ChiefError("live preflight requires the herdr executable")
        for name, command in (
            ("herdr_version", [herdr, "--version"]),
            ("herdr_status", [herdr, "status", "--json"]),
            ("herdr_help", [herdr, "--help"]),
        ):
            result = run_command(command)
            detail = result.stdout.strip() or result.stderr.strip()
            checks.append(check(name, result.returncode == 0, detail[:1000]))

    ready = all(item["ok"] for item in checks if item["required"])
    return checks, ready


def command_doctor(args: argparse.Namespace) -> None:
    checks, ready = doctor(Path(args.repository).resolve(), args.live)
    if args.json:
        print(json.dumps({"ready": ready, "checks": checks}, indent=2, sort_keys=True))
    else:
        for item in checks:
            status = "PASS" if item["ok"] else ("WARN" if not item["required"] else "FAIL")
            print(f"{status:4} {item['name']}: {item['detail']}")
        print("READY" if ready else "NOT READY")
    if not ready:
        raise ChiefError("doctor found one or more required failures")


def command_model_route(args: argparse.Namespace) -> None:
    profile = resolve_model_profile(Path(args.routing).resolve(), args.role)
    command = codex_launch_command(profile)
    if args.shell:
        print(shlex.join(command))
        return
    print(json.dumps({**profile, "command": command}, indent=2, sort_keys=True))


def command_launch_worker(args: argparse.Namespace) -> None:
    if args.role == "chief":
        raise ChiefError(
            "the chief role must start the root Codex process; use model-route --role chief"
        )
    profile = resolve_model_profile(Path(args.routing).resolve(), args.role)
    cwd = Path(args.cwd).resolve()
    if not cwd.is_dir():
        raise ChiefError(f"worker cwd does not exist: {cwd}")
    command = herdr_worker_launch_command(
        herdr=args.herdr,
        name=args.name,
        cwd=cwd,
        workspace=args.workspace,
        split=args.split,
        profile=profile,
    )
    if args.dry_run:
        print(
            json.dumps(
                {**profile, "launch_command": command},
                indent=2,
                sort_keys=True,
            )
        )
        return

    _, ready = doctor(Path(args.repository).resolve(), live=True)
    if not ready:
        raise ChiefError("live worker launch preflight failed")
    result = run_command(command)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ChiefError(f"Herdr worker launch failed: {detail}")
    print(
        json.dumps(
            {
                **profile,
                "name": args.name,
                "cwd": str(cwd),
                "workspace": args.workspace,
                "herdr_result": result.stdout.strip() or result.stderr.strip(),
                "next": (
                    "Wait for idle, read the startup footer, and report the "
                    "confirmed model and effort as pane metadata before delegation."
                ),
            },
            indent=2,
            sort_keys=True,
        )
    )


def command_watch_agents(args: argparse.Namespace) -> None:
    panes = list(dict.fromkeys(args.pane))
    commands = herdr_attention_wait_commands(
        args.herdr, panes, args.terminal_status, args.timeout_ms
    )
    if args.dry_run:
        print(
            json.dumps(
                {
                    "panes": panes,
                    "terminal_status": args.terminal_status,
                    "subscriptions": [command for _, _, command in commands],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return

    live_herdr_preflight(args.herdr)
    before: dict[str, dict[str, str]] = {}
    for pane in panes:
        pane_result = run_command([args.herdr, "pane", "get", pane])
        read_result = run_command(
            [
                args.herdr,
                "pane",
                "read",
                pane,
                "--source",
                "recent-unwrapped",
                "--lines",
                str(args.lines),
            ]
        )
        if pane_result.returncode or read_result.returncode:
            detail = (
                pane_result.stderr.strip()
                or read_result.stderr.strip()
                or pane_result.stdout.strip()
                or read_result.stdout.strip()
            )
            raise ChiefError(f"cannot inspect Herdr pane {pane}: {detail}")
        before[pane] = {
            "pane": pane_result.stdout.strip(),
            "transcript": read_result.stdout.strip(),
        }

    event = wait_for_agent_attention(
        herdr=args.herdr,
        panes=panes,
        terminal_status=args.terminal_status,
        timeout_ms=args.timeout_ms,
    )
    pane = event["pane"]
    pane_result = run_command([args.herdr, "pane", "get", pane])
    read_result = run_command(
        [
            args.herdr,
            "pane",
            "read",
            pane,
            "--source",
            "recent-unwrapped",
            "--lines",
            str(args.lines),
        ]
    )
    event.update(
        {
            "before": before,
            "current_pane": pane_result.stdout.strip() or pane_result.stderr.strip(),
            "current_transcript": read_result.stdout.strip() or read_result.stderr.strip(),
            "next": (
                "Handle a blocked question within established authority, or verify "
                "the completed worker claim. Restart one watch for agents that remain working."
            ),
        }
    )
    print(json.dumps(event, indent=2, sort_keys=True))


def command_arm_monitor(args: argparse.Namespace) -> None:
    panes = list(dict.fromkeys(args.pane))
    if args.chief_pane in panes:
        raise ChiefError("the Chief pane cannot also be a managed worker pane")
    monitor_id = args.monitor_id or uuid.uuid4().hex
    runtime = Path(args.runtime).resolve()
    state_path = runtime / f"{monitor_id}.json"
    log_path = runtime / f"{monitor_id}.log"
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_monitor",
        "--monitor-id",
        monitor_id,
        "--state",
        str(state_path),
        "--chief-pane",
        args.chief_pane,
        "--terminal-status",
        args.terminal_status,
        "--timeout-ms",
        str(args.timeout_ms),
        "--herdr",
        args.herdr,
    ]
    for pane in panes:
        command.extend(["--pane", pane])
    if args.dry_run:
        print(
            json.dumps(
                {
                    "monitor_id": monitor_id,
                    "state": str(state_path),
                    "log": str(log_path),
                    "command": command,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return

    live_herdr_preflight(args.herdr)
    runtime.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as log:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            text=True,
        )
    print(
        json.dumps(
            {
                "monitor_id": monitor_id,
                "pid": process.pid,
                "chief_pane": args.chief_pane,
                "worker_panes": panes,
                "state": str(state_path),
                "log": str(log_path),
                "next": "The monitor will wake the Chief pane on blocked or completion.",
            },
            indent=2,
            sort_keys=True,
        )
    )


def command_prepare_classhub(args: argparse.Namespace) -> None:
    repository = Path(args.repository).resolve()
    taskctl.verify_repository(repository)
    branch_result = taskctl.git_run(repository, ["branch", "--show-current"])
    target_branch = branch_result.stdout.strip()
    if branch_result.returncode or not target_branch:
        raise ChiefError("ClassHub must be on a named target branch before task creation")
    status_result = taskctl.git_run(repository, ["status", "--porcelain"])
    if status_result.returncode or status_result.stdout.strip():
        raise ChiefError(
            "ClassHub target checkout must be clean before locking a task base; "
            "preserve or finish existing user changes first"
        )
    base_revision = taskctl.git_revision(repository, "HEAD")
    for command in args.verification:
        taskctl.verification_argv(command)
    output_dir = (
        Path(args.output_dir).resolve()
        if args.output_dir
        else (DEFAULT_RUNTIME / args.task_id).resolve()
    )
    task_path = output_dir / f"{args.task_id}.task.json"
    prompt_path = output_dir / f"{args.task_id}.prompt.md"
    layers = [str(repository / "AGENTS.md"), *args.instruction_layer]
    excluded = list(dict.fromkeys([*PROTECTED_PATTERNS, *args.does_not_own]))
    task = {
        "artifact_type": "herdr_task",
        "schema_version": taskctl.SCHEMA_VERSION,
        "project_id": "classhub",
        "task_id": args.task_id,
        "repository": str(repository),
        "target_branch": target_branch,
        "base_revision": base_revision,
        "lane": args.lane,
        "workspace": args.workspace or f"classhub-{args.task_id}",
        "owner": args.owner,
        "objective": args.objective,
        "context": f"ClassHub lane: {args.lane}. {args.context}",
        "requirements": args.requirement,
        "owns": args.owns,
        "does_not_own": excluded,
        "verification": args.verification,
        "authority": {
            "edit": True,
            "commit": True,
            "network": False,
            "external_actions": [],
        },
        "done_when": args.done_when,
        "dependencies": args.dependency,
        "instruction_layers": layers,
    }
    taskctl.validate_task(task, task_path)
    taskctl.write_json(task_path, task)
    prompt = taskctl.render_prompt(task, task_path)
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(prompt, encoding="utf-8")
    result = {
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "lane": args.lane,
        "task": str(task_path),
        "prompt": str(prompt_path),
        "next": [
            "Record the ClassHub intake with bin/harness.",
            "Run chiefctl doctor --live inside the Herdr-managed root pane.",
            "Create the writer worktree and submit the rendered prompt through herdr pane run.",
        ],
    }
    print(json.dumps(result, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ClassHub Engineering Chief of Staff workflow helper."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    doctor_parser = commands.add_parser("doctor", help="check local or live workflow prerequisites")
    doctor_parser.add_argument("--repository", default=str(DEFAULT_REPOSITORY))
    doctor_parser.add_argument("--live", action="store_true", help="run the mandatory Herdr preflight")
    doctor_parser.add_argument("--json", action="store_true")
    doctor_parser.set_defaults(handler=command_doctor)

    routing = commands.add_parser(
        "model-route",
        help="resolve the explicit Codex model and effort for a Chief role",
    )
    routing.add_argument(
        "--routing",
        default=str(DEFAULT_MODEL_ROUTING),
        help="path to the role-to-model routing JSON",
    )
    routing.add_argument("--role", required=True)
    routing.add_argument(
        "--shell",
        action="store_true",
        help="print only a shell-safe Codex launch command",
    )
    routing.set_defaults(handler=command_model_route)

    launch = commands.add_parser(
        "launch-worker",
        help="start a Herdr coding worker using the configured role profile",
    )
    launch.add_argument("--role", required=True)
    launch.add_argument("--name", required=True)
    launch.add_argument("--cwd", required=True)
    launch.add_argument("--workspace")
    launch.add_argument("--split", choices=("right", "down"), default="right")
    launch.add_argument("--routing", default=str(DEFAULT_MODEL_ROUTING))
    launch.add_argument("--herdr", default="herdr")
    launch.add_argument("--repository", default=str(DEFAULT_REPOSITORY))
    launch.add_argument(
        "--dry-run",
        action="store_true",
        help="render the Herdr launch command without controlling Herdr",
    )
    launch.set_defaults(handler=command_launch_worker)

    watch = commands.add_parser(
        "watch-agents",
        help="wait event-first for the first blocked or completed managed agent",
    )
    watch.add_argument("--pane", action="append", required=True)
    watch.add_argument(
        "--terminal-status",
        choices=("done", "idle"),
        default="done",
        help="completion state expected from pane visibility",
    )
    watch.add_argument("--timeout-ms", type=int, default=900000)
    watch.add_argument("--lines", type=int, default=160)
    watch.add_argument("--herdr", default="herdr")
    watch.add_argument(
        "--dry-run",
        action="store_true",
        help="render subscriptions without controlling Herdr",
    )
    watch.set_defaults(handler=command_watch_agents)

    arm = commands.add_parser(
        "arm-monitor",
        help="start a detached Herdr watcher that wakes an idle Chief pane",
    )
    arm.add_argument("--chief-pane", required=True)
    arm.add_argument("--pane", action="append", required=True)
    arm.add_argument("--terminal-status", choices=("done", "idle"), default="done")
    arm.add_argument("--timeout-ms", type=int, default=1800000)
    arm.add_argument("--herdr", default="herdr")
    arm.add_argument("--runtime", default=str(DEFAULT_MONITOR_RUNTIME))
    arm.add_argument("--monitor-id")
    arm.add_argument("--dry-run", action="store_true")
    arm.set_defaults(handler=command_arm_monitor)

    internal_monitor = commands.add_parser("_monitor", help=argparse.SUPPRESS)
    internal_monitor.add_argument("--monitor-id", required=True)
    internal_monitor.add_argument("--state", required=True)
    internal_monitor.add_argument("--chief-pane", required=True)
    internal_monitor.add_argument("--pane", action="append", required=True)
    internal_monitor.add_argument(
        "--terminal-status", choices=("done", "idle"), default="done"
    )
    internal_monitor.add_argument("--timeout-ms", type=int, required=True)
    internal_monitor.add_argument("--herdr", default="herdr")
    internal_monitor.set_defaults(handler=run_background_monitor)

    prepare = commands.add_parser("prepare-classhub", help="create a ClassHub task and rendered writer prompt")
    prepare.add_argument("--task-id", required=True)
    prepare.add_argument("--lane", choices=("tiny", "normal", "high-risk"), required=True)
    prepare.add_argument("--objective", required=True)
    prepare.add_argument("--context", required=True)
    prepare.add_argument("--requirement", action="append", required=True)
    prepare.add_argument("--owns", action="append", required=True)
    prepare.add_argument("--does-not-own", action="append", default=[])
    prepare.add_argument("--verification", action="append", required=True)
    prepare.add_argument("--done-when", action="append", required=True)
    prepare.add_argument("--dependency", action="append", default=[])
    prepare.add_argument("--instruction-layer", action="append", default=[])
    prepare.add_argument("--owner", default="classhub-writer")
    prepare.add_argument("--workspace")
    prepare.add_argument("--repository", default=str(DEFAULT_REPOSITORY))
    prepare.add_argument("--output-dir")
    prepare.set_defaults(handler=command_prepare_classhub)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.handler(args)
    except (ChiefError, taskctl.ArtifactError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
