import concurrent.futures
import json
import os
import pathlib
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

EVAL = pathlib.Path(__file__).resolve().parents[1] / "eval"
sys.path.insert(0, str(EVAL))
import kit
import claude_arm
import matrix

TASK = EVAL / "tasks" / "trivial-edit"


class EvalIsolation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()

    def command(self, name, *args):
        return subprocess.run(
            [sys.executable, "-B", EVAL / name, *args],
            capture_output=True, text=True, timeout=90, cwd=self.root,
            env={**os.environ, "ACORE_EVAL_ROOT": str(self.root)},
        )

    def test_simultaneous_validations_keep_existing_work(self):
        marker = self.root / "validate" / "trivial-edit" / "start" / "out" / "proof"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"session A")
        before = set(self.root.rglob("*"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            runs = [pool.submit(self.command, "validate_task.py", TASK) for _ in range(2)]
            for run in runs:
                result = run.result()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines()[-1], "VALID")
        self.assertEqual(set(self.root.rglob("*")), before)
        self.assertEqual(marker.read_bytes(), b"session A")

    def test_overlay_cleans_up_after_success_and_failure(self):
        good = self.command("try_overlay.py", TASK, TASK / "ref" / "good")
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertTrue(json.loads(good.stdout)["primary_pass"])
        self.assertEqual(list(self.root.iterdir()), [])
        broken = self.root / "broken"
        broken.mkdir()
        (broken / "_delete.txt").write_text("../outside\n")
        bad = self.command("try_overlay.py", TASK, broken)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("outside the cell repository", bad.stderr)
        self.assertEqual(list(self.root.iterdir()), [broken])

    def test_explicit_cell_cannot_replace_existing_work(self):
        task = kit.load_task(TASK)
        cell = kit.build_cell(task, self.root / "saved")
        marker = cell / "out" / "proof"
        marker.write_bytes(b"keep")
        alias = self.root / "alias"
        alias.symlink_to(cell)
        for path in (cell, alias):
            with self.assertRaises(FileExistsError):
                kit.build_cell(task, path)
            self.assertEqual(marker.read_bytes(), b"keep")

    def test_only_one_writer_can_resume_a_run(self):
        log = self.root / "run.jsonl"
        with kit.locked_log(log) as owner:
            owner.write("first\n")
            with self.assertRaisesRegex(SystemExit, "Another session"):
                with kit.locked_log(log):
                    self.fail("acquired a second writer")
        with kit.locked_log(log) as next_owner:
            next_owner.write("second\n")
        self.assertEqual(log.read_text(), "first\nsecond\n")

    def test_named_workflow_cannot_replace_active_work(self):
        marker = self.root / ".runs" / "active" / "arm.workflow.js"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"session A")
        with patch.object(claude_arm, "REPO", self.root), self.assertRaises(FileExistsError):
            claude_arm.prepare(Mock(run="active"))
        self.assertEqual(marker.read_bytes(), b"session A")

    def test_judge_preserves_other_sessions(self):
        marker = self.root / "judge" / "controls" / "answers.json"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"session A")
        result = self.command("judge.py", "prepare-controls")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists", result.stderr)
        self.assertEqual(marker.read_bytes(), b"session A")

    def test_matrix_attempts_preserve_the_previous_cell(self):
        seen = []

        def run(cell, *args):
            seen.append(cell)
            (cell / "out" / "final.txt").write_text(str(len(seen)))
            return {"errors": [], "steps": len(seen) - 1}

        job = {"task": TASK, "variant": "none", "model": "fixture", "rep": 0}
        with patch.object(kit, "run_opencode", run), patch.object(kit, "score_cell", return_value={}), patch.object(matrix.time, "sleep"):
            record = matrix.run_one(job, self.root, 1, 2)
        self.assertIsNone(record["infra_failure"])
        self.assertEqual([(cell / "out" / "final.txt").read_text() for cell in seen], ["1", "2"])

    def test_cancel_validation_stops_setup_and_cleans_scratch(self):
        ready = self.root / "ready"
        os.mkfifo(ready)
        fd = os.open(ready, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, fd)
        task = self.root / "fixture"
        (task / "repo").mkdir(parents=True)
        (task / "task.json").write_text('{"id":"cancel","primary":["ok"]}')
        (task / "setup.py").write_text("""import os, signal
signal.alarm(15)
with open("ready", "w") as pipe:
    print(os.getpid(), file=pipe)
signal.pause()
""")
        with subprocess.Popen(
            [sys.executable, "-B", EVAL / "validate_task.py", task], cwd=self.root,
            env={**os.environ, "ACORE_EVAL_ROOT": str(self.root)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as validation:
            try:
                self.assertTrue(select.select([fd], [], [], 10)[0])
                child = int(os.read(fd, 64))
            finally:
                validation.terminate()
                validation.communicate(timeout=10)
        self.assertNotEqual(validation.returncode, 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        self.assertEqual(set(self.root.iterdir()), {ready, task})
