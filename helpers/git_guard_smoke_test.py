from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from tooling.git_guard import (
    GuardError, ensure_index_preserves_repository_state,
    pre_push_check, rebase_from_remote, safe_stage,
)
from tooling.repository_policy import is_owner_protected_path, automation_stage_paths


def _run(root: Path, *args: str) -> str:
    proc = subprocess.run(list(args), cwd=root, text=True, capture_output=True, check=False)
    if proc.returncode:
        raise AssertionError(f"Command failed ({proc.returncode}): {' '.join(args)}\n{proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class GitGuardTests(unittest.TestCase):
    def test_classification(self):
        cases = {
            "data/current_context.json": True,
            "archive/yf_history.csv": True,
            "archive/nested/state.json": True,
            "archive/archive_reader.py": False,
            "archive/schemas.py": False,
            "loaders/market_loader.py": False,
            "openai_artifacts/current.json": True,
            "openai_artifacts/evaluated.json": True,
            "openai_artifacts/attempts/local.json": True,
            "automation_artifacts/runs.jsonl": True,
            "automation_artifacts/status.json": True,
            "requirements.txt": False,
        }
        for relative, expected in cases.items():
            self.assertIs(is_owner_protected_path(relative), expected, relative)
        self.assertIn("openai_artifacts/attempts/", automation_stage_paths("publication"))

    def test_divergent_remote_and_local(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, root, worker = base / "origin.git", base / "repo", base / "worker"
            root.mkdir()
            _run(base, "git", "init", "--bare", str(remote))
            _run(root, "git", "init", "-b", "main")
            for name in (root,):
                _run(name, "git", "config", "user.email", "git-guard-test@example.invalid")
                _run(name, "git", "config", "user.name", "AI Macro git-guard test")
            _run(root, "git", "remote", "add", "origin", str(remote))
            retained = ["archive/yf_history.csv", "data/state.csv", "openai_artifacts/current.json",
                        "openai_artifacts/evaluated.json", "automation_artifacts/runs.jsonl",
                        "openai_artifacts/attempts/old.json"]
            for relative in retained:
                _write(root, relative, "baseline\n")
            _write(root, "app.py", "VALUE = 1\n")
            _write(root, "archive/archive_reader.py", "VALUE = 1\n")
            _run(root, "git", "add", "-A")
            _run(root, "git", "commit", "-m", "base")
            _run(root, "git", "push", "-u", "origin", "main")
            _run(base, "git", "clone", "-b", "main", str(remote), str(worker))
            _run(worker, "git", "config", "user.email", "worker@example.invalid")
            _run(worker, "git", "config", "user.name", "worker")
            # Simulate a daily upstream refresh after the owner's checkout.
            for relative in retained:
                _write(worker, relative, "remote-authoritative\n")
            collision = "data/canonical/new.parquet"
            _write(worker, collision, "remote-new\n")
            _run(worker, "git", "add", "-A")
            _run(worker, "git", "commit", "-m", "automation refresh")
            _run(worker, "git", "push", "origin", "main")
            # Local tests change stale data and create an independent attempt.
            for relative in retained:
                _write(root, relative, "local-test\n")
            local_attempt = "openai_artifacts/attempts/local.json"
            _write(root, local_attempt, "local-only\n")
            _write(root, collision, "local-collision\n")
            _write(root, "archive/new_retained.json", "local-only\n")
            _write(root, "app.py", "VALUE = 2\n")
            _write(root, "archive/archive_reader.py", "VALUE = 2\n")
            _write(root, "archive/new_source.py", "VALUE = 1\n")
            staged, protected, _ = safe_stage(root)
            self.assertEqual(set(staged), {"app.py", "archive/archive_reader.py", "archive/new_source.py"})
            self.assertTrue(set(retained + [local_attempt, collision]).issubset(protected))
            ensure_index_preserves_repository_state(root)
            for path in retained + [local_attempt]:
                _run(root, "git", "add", "--", path)
                with self.assertRaises(GuardError):
                    ensure_index_preserves_repository_state(root)
                _run(root, "git", "reset", "--quiet", "HEAD", "--", path)
            _run(root, "git", "commit", "-m", "owner source change")
            _run(root, "git", "add", "--", local_attempt)
            replaced = rebase_from_remote(root)
            self.assertIn(collision, replaced)
            pre_push_check(root)
            _run(root, "git", "push", "origin", "main")
            for relative in retained:
                self.assertEqual(_run(root, "git", "show", f"origin/main:{relative}"), "remote-authoritative")
                self.assertEqual((root / relative).read_text(), "remote-authoritative\n")
            self.assertEqual(_run(root, "git", "show", "origin/main:app.py"), "VALUE = 2")
            self.assertEqual(_run(root, "git", "show", "origin/main:archive/archive_reader.py"), "VALUE = 2")
            self.assertEqual((root / local_attempt).read_text(), "local-only\n")
            self.assertNotIn(local_attempt, _run(root, "git", "ls-tree", "-r", "--name-only", "origin/main").splitlines())
            # A manually committed protected change must still block publication.
            _write(root, "openai_artifacts/current.json", "bad local replacement\n")
            _run(root, "git", "add", "openai_artifacts/current.json")
            _run(root, "git", "commit", "-m", "deliberately unsafe test commit")
            with self.assertRaises(GuardError):
                pre_push_check(root)
            with self.assertRaises(GuardError):
                rebase_from_remote(root)


if __name__ == "__main__":
    unittest.main()
