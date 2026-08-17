from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
import json
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "herdr-orchestrator"))

import chiefctl  # noqa: E402


class ChiefCtlTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.repository = self.root / "classhub"
        self.repository.mkdir()
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(self.repository)], check=True
        )
        subprocess.run(
            ["git", "-C", str(self.repository), "config", "user.email", "chief@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repository), "config", "user.name", "Chief Test"],
            check=True,
        )
        (self.repository / "AGENTS.md").write_text("# ClassHub rules\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(self.repository), "add", "AGENTS.md"], check=True
        )
        subprocess.run(
            ["git", "-C", str(self.repository), "commit", "-qm", "base"], check=True
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_prepare_classhub_creates_contract_and_prompt(self) -> None:
        output = self.root / "runtime"
        args = Namespace(
            repository=str(self.repository),
            output_dir=str(output),
            task_id="invoice-fix",
            lane="high-risk",
            objective="Fix invoice totals",
            context="Totals are wrong after package changes.",
            requirement=["Preserve existing paid totals"],
            owns=["app/Modules/Invoice/**", "tests/Feature/Invoice/**"],
            does_not_own=["database/migrations/**"],
            verification=["bin/test-safe tests/Feature/Invoice"],
            done_when=["Invoice regression passes"],
            dependency=[],
            instruction_layer=[],
            owner="classhub-writer",
            workspace=None,
        )

        with redirect_stdout(StringIO()):
            chiefctl.command_prepare_classhub(args)

        task_path = output / "invoice-fix.task.json"
        prompt_path = output / "invoice-fix.prompt.md"
        self.assertTrue(task_path.is_file())
        self.assertTrue(prompt_path.is_file())
        task = __import__("json").loads(task_path.read_text())
        self.assertEqual(task["project_id"], "classhub")
        self.assertEqual(task["target_branch"], "main")
        self.assertEqual(task["lane"], "high-risk")
        self.assertEqual(len(task["base_revision"]), 40)
        self.assertIn(".env", task["does_not_own"])
        self.assertIn("AGENTS.md", task["does_not_own"])
        self.assertIn("ClassHub lane: high-risk", task["context"])
        self.assertIn("# ClassHub rules", prompt_path.read_text())

    def test_prepare_refuses_to_lock_a_dirty_target_checkout(self) -> None:
        (self.repository / "uncommitted.txt").write_text("user work\n")
        args = Namespace(
            repository=str(self.repository),
            output_dir=str(self.root / "runtime"),
            task_id="unsafe-start",
            lane="tiny",
            objective="Small fix",
            context="A small issue.",
            requirement=["Behavior is corrected"],
            owns=["app/**"],
            does_not_own=[],
            verification=["bin/test-safe tests/Feature/FocusedTest.php"],
            done_when=["Focused check passes"],
            dependency=[],
            instruction_layer=[],
            owner="classhub-writer",
            workspace=None,
        )

        with self.assertRaisesRegex(chiefctl.ChiefError, "must be clean"):
            chiefctl.command_prepare_classhub(args)

    def test_model_routing_uses_explicit_chief_and_worker_profiles(self) -> None:
        routing = self.root / "model-routing.json"
        routing.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profiles": {
                        "chief": {
                            "model": "gpt-5.6-terra",
                            "effort": "medium",
                        },
                        "worker": {
                            "model": "gpt-5.6-luna",
                            "effort": "high",
                        },
                    },
                    "roles": {
                        "chief": "chief",
                        "writer": "worker",
                        "reviewer": "worker",
                    },
                }
            ),
            encoding="utf-8",
        )

        chief = chiefctl.resolve_model_profile(routing, "chief")
        writer = chiefctl.resolve_model_profile(routing, "writer")

        self.assertEqual(chief["model"], "gpt-5.6-terra")
        self.assertEqual(chief["effort"], "medium")
        self.assertEqual(writer["model"], "gpt-5.6-luna")
        self.assertEqual(writer["effort"], "high")
        self.assertEqual(
            chiefctl.codex_launch_command(writer),
            [
                "codex",
                "-m",
                "gpt-5.6-luna",
                "-c",
                'model_reasoning_effort="high"',
            ],
        )

    def test_worker_launch_command_uses_role_profile(self) -> None:
        profile = {
            "role": "writer",
            "profile": "worker",
            "model": "gpt-5.6-luna",
            "effort": "high",
        }

        command = chiefctl.herdr_worker_launch_command(
            herdr="herdr",
            name="classhub-writer",
            cwd=self.repository,
            workspace="w42",
            split="right",
            profile=profile,
        )

        self.assertEqual(
            command,
            [
                "herdr",
                "agent",
                "start",
                "classhub-writer",
                "--cwd",
                str(self.repository),
                "--split",
                "right",
                "--no-focus",
                "--workspace",
                "w42",
                "--",
                "codex",
                "-m",
                "gpt-5.6-luna",
                "-c",
                'model_reasoning_effort="high"',
            ],
        )

    def test_launch_worker_dry_run_uses_resolved_profile(self) -> None:
        routing = self.root / "model-routing.json"
        routing.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profiles": {
                        "chief": {"model": "gpt-5.6-terra", "effort": "medium"},
                        "worker": {"model": "gpt-5.6-luna", "effort": "high"},
                    },
                    "roles": {"chief": "chief", "writer": "worker"},
                }
            ),
            encoding="utf-8",
        )
        args = Namespace(
            role="writer",
            routing=str(routing),
            cwd=str(self.repository),
            herdr="herdr",
            name="classhub-writer",
            workspace=None,
            split="right",
            dry_run=True,
            repository=str(self.repository),
        )

        output = StringIO()
        with redirect_stdout(output):
            chiefctl.command_launch_worker(args)

        value = json.loads(output.getvalue())
        self.assertEqual(value["model"], "gpt-5.6-luna")
        self.assertEqual(value["effort"], "high")
        self.assertIn("--no-focus", value["launch_command"])

    def test_worker_profile_can_disable_sandbox_and_approval_prompts(self) -> None:
        routing = self.root / "model-routing.json"
        routing.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "profiles": {
                        "chief": {"model": "gpt-5.6-terra", "effort": "medium"},
                        "worker": {
                            "model": "gpt-5.6-luna",
                            "effort": "high",
                            "sandbox": "danger-full-access",
                            "approval_policy": "never",
                        },
                    },
                    "roles": {"chief": "chief", "writer": "worker"},
                }
            ),
            encoding="utf-8",
        )

        writer = chiefctl.resolve_model_profile(routing, "writer")
        command = chiefctl.codex_launch_command(writer)

        self.assertEqual(writer["sandbox"], "danger-full-access")
        self.assertEqual(writer["approval_policy"], "never")
        self.assertEqual(
            command[-4:],
            [
                "--sandbox",
                "danger-full-access",
                "--ask-for-approval",
                "never",
            ],
        )

    def test_attention_wait_commands_cover_blocked_and_done_for_each_pane(self) -> None:
        commands = chiefctl.herdr_attention_wait_commands(
            "herdr", ["w1:p1", "w1:p2"], "done", 900000
        )

        self.assertEqual(
            [(pane, status) for pane, status, _ in commands],
            [
                ("w1:p1", "blocked"),
                ("w1:p1", "done"),
                ("w1:p2", "blocked"),
                ("w1:p2", "done"),
            ],
        )
        self.assertEqual(
            commands[1][2],
            [
                "herdr",
                "wait",
                "agent-status",
                "w1:p1",
                "--status",
                "done",
                "--timeout",
                "900000",
            ],
        )

    def test_watch_agents_dry_run_deduplicates_panes(self) -> None:
        args = Namespace(
            pane=["w1:p1", "w1:p1"],
            terminal_status="idle",
            timeout_ms=120000,
            lines=160,
            herdr="herdr",
            dry_run=True,
        )

        output = StringIO()
        with redirect_stdout(output):
            chiefctl.command_watch_agents(args)

        value = json.loads(output.getvalue())
        self.assertEqual(value["panes"], ["w1:p1"])
        self.assertEqual(len(value["subscriptions"]), 2)
        self.assertIn("idle", value["subscriptions"][1])

    def test_arm_monitor_dry_run_builds_detached_monitor_command(self) -> None:
        args = Namespace(
            chief_pane="w1:p1",
            pane=["w1:p2", "w1:p2", "w1:p3"],
            terminal_status="done",
            timeout_ms=1800000,
            herdr="herdr",
            runtime=str(self.root / "monitors"),
            monitor_id="monitor-1",
            dry_run=True,
        )

        output = StringIO()
        with redirect_stdout(output):
            chiefctl.command_arm_monitor(args)

        value = json.loads(output.getvalue())
        self.assertEqual(value["monitor_id"], "monitor-1")
        self.assertEqual(value["command"].count("--pane"), 2)
        self.assertIn("w1:p1", value["command"])
        self.assertIn("w1:p2", value["command"])
        self.assertIn("w1:p3", value["command"])

    def test_monitor_wake_message_requires_immediate_root_continuation(self) -> None:
        message = chiefctl.monitor_wake_message(
            {"pane": "w1:p2", "event": "done", "wait_output": ""}
        )

        self.assertIn("Resume orchestration now", message)
        self.assertIn("w1:p2", message)
        self.assertIn("Root verification", message)

    def test_arm_monitor_rejects_chief_as_worker(self) -> None:
        args = Namespace(
            chief_pane="w1:p1",
            pane=["w1:p1"],
            terminal_status="done",
            timeout_ms=1800000,
            herdr="herdr",
            runtime=str(self.root / "monitors"),
            monitor_id="monitor-1",
            dry_run=True,
        )

        with self.assertRaisesRegex(chiefctl.ChiefError, "Chief pane"):
            chiefctl.command_arm_monitor(args)


if __name__ == "__main__":
    unittest.main()
