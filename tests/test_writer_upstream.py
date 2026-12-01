from __future__ import annotations

import hashlib
import importlib.util
import contextlib
import io
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "tooling"
sys.path.insert(0, str(SCRIPTS))
SCRIPT = Path(os.environ.get("WIKI_WRITER_UNDER_TEST", str(SCRIPTS / "wiki_write_integrity.py")))
SPEC = importlib.util.spec_from_file_location("wiki_write_integrity_under_test", SCRIPT)
writer = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = writer
SPEC.loader.exec_module(writer)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CanonicalWikiWriterTests(unittest.TestCase):
    def test_committed_cleanup_failure_inside_unrelated_except_context(self):
        try:
            raise ValueError('unrelated caller exception')
        except ValueError:
            self.test_cli_distinguishes_committed_cleanup_failure_from_prewrite_rejection()

    def test_cli_distinguishes_committed_cleanup_failure_from_prewrite_rejection(self):
        for fault, expected_code, expected_bytes in (
            ('release', 5, b'new'), ('cleanup', 5, b'new'), ('gate', 2, b'old'),
        ):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                vault, wiki, gate = self.make_vault(Path(tmp))
                target = wiki / 'Outcome.md'
                target.write_bytes(b'old')
                candidate = Path(tmp) / 'candidate.md'
                candidate.write_bytes(b'new')
                fault_name = {'release': '_release_owned_lock', 'cleanup': '_cleanup_prepared',
                              'gate': '_run_gate'}[fault]
                fault_error = (writer.WikiWriteGateRejected('denied') if fault == 'gate'
                               else writer.WikiWriteLockIntegrityError('cleanup fault'))
                stderr = io.StringIO()
                with mock.patch.object(writer, 'DEFAULT_VAULT_ROOT', vault), \
                     mock.patch.object(writer, '_production_gate_for_relative', return_value=gate), \
                     mock.patch.object(writer, fault_name, side_effect=fault_error), \
                     contextlib.redirect_stderr(stderr):
                    code = writer.main(['--target', str(target), '--candidate-file', str(candidate),
                                        '--base-sha256', sha(b'old')])
                self.assertEqual(code, expected_code, stderr.getvalue())
                self.assertEqual(target.read_bytes(), expected_bytes)
                if fault != 'gate':
                    self.assertIn('WRITTEN_CLEANUP_FAILED', stderr.getvalue())
                    self.assertIn(sha(b'new'), stderr.getvalue())

    def test_cli_unproven_rollback_has_distinct_unknown_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault, wiki, gate = self.make_vault(Path(tmp))
            target = wiki / 'Unknown.md'
            target.write_bytes(b'old')
            candidate = Path(tmp) / 'candidate.md'
            candidate.write_bytes(b'new')
            install = writer._install_prepared
            def install_then_fail(item):
                install(item)
                raise OSError('post-install fault')
            stderr = io.StringIO()
            with mock.patch.object(writer, 'DEFAULT_VAULT_ROOT', vault), \
                 mock.patch.object(writer, '_production_gate_for_relative', return_value=gate), \
                 mock.patch.object(writer, '_install_prepared', side_effect=install_then_fail), \
                 mock.patch.object(writer, '_restore_prepared', side_effect=OSError('rollback fault')), \
                 contextlib.redirect_stderr(stderr):
                code = writer.main(['--target', str(target), '--candidate-file', str(candidate),
                                    '--base-sha256', sha(b'old')])
            self.assertEqual(code, 6, stderr.getvalue())
            self.assertEqual(target.read_bytes(), b'new')
            self.assertIn('WRITE_STATE_UNKNOWN', stderr.getvalue())
            self.assertTrue(list(wiki.glob('.wiki-write-batch-*.journal.json')))

    def make_vault(self, root: Path, gate_body: str = "raise SystemExit(0)\n"):
        vault = root / "OwnerVault"
        wiki = vault / "wiki"
        scripts = vault / "scripts"
        wiki.mkdir(parents=True)
        scripts.mkdir()
        gate = scripts / "wiki_write_gate.py"
        gate.write_text(gate_body, encoding="utf-8")
        return vault, wiki, gate

    def test_single_write_installs_the_exact_gated_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            captured = root / "captured.bin"
            gate_body = textwrap.dedent(f"""
                import argparse
                from pathlib import Path
                parser = argparse.ArgumentParser()
                parser.add_argument('--path')
                parser.add_argument('--content-file')
                args = parser.parse_args()
                Path({str(captured)!r}).write_bytes(Path(args.content_file).read_bytes())
                raise SystemExit(0)
            """)
            vault, wiki, gate = self.make_vault(root, gate_body)
            target = wiki / "Exact.md"
            original = b"# old\r\n"
            candidate = "# 新\r\n".encode("utf-8")
            target.write_bytes(original)
            receipt = writer.gated_atomic_replace(
                target,
                candidate,
                expected_base_sha256=sha(original),
                vault_root=vault,
                gate_path=gate,
                python_executable=Path(sys.executable),
            )
            self.assertEqual(captured.read_bytes(), candidate)
            self.assertEqual(target.read_bytes(), candidate)
            self.assertEqual(receipt.written_sha256, sha(candidate))

    def test_personal_journal_targets_are_excluded_from_standalone_edition(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault, _wiki, _gate = self.make_vault(Path(tmp))
            journal = vault / "personal" / "journal"
            journal.mkdir(parents=True)
            for name in ("J-个人日记.md", "J-个人日记-202608.md", "行业八卦-2026Q2.md", "J-家庭日记.md"):
                with self.assertRaises(writer.WikiWriteError):
                    writer._validate_target(journal / name,vault)

    def test_other_personal_paths_stay_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault, _wiki, _gate = self.make_vault(Path(tmp))
            journal = vault / "personal" / "journal"
            (journal / "sub").mkdir(parents=True)
            (vault / "business").mkdir()
            for target in (
                journal / "sample-private-note.md",
                journal / "J-个人日记-202613.md",
                journal / "sub" / "J-个人日记.md",
                vault / "business" / "行业八卦-2026Q2.md",
            ):
                target.write_bytes(b"x")
                with self.assertRaises(writer.WikiWriteError, msg=str(target)):
                    writer._validate_target(target, vault)

    def test_batch_gate_failure_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gate_body = textwrap.dedent("""
                import argparse
                parser = argparse.ArgumentParser()
                parser.add_argument('--path')
                parser.add_argument('--content-file')
                args = parser.parse_args()
                raise SystemExit(1 if args.path.endswith('B.md') else 0)
            """)
            vault, wiki, gate = self.make_vault(root, gate_body)
            originals = {wiki / "A.md": b"A-old", wiki / "B.md": b"B-old"}
            for target, data in originals.items():
                target.write_bytes(data)
            requests = [
                writer.WikiWriteRequest(target, target.stem.encode(), sha(data))
                for target, data in originals.items()
            ]
            with self.assertRaises(writer.WikiWriteGateRejected):
                writer.gated_atomic_batch_replace(
                    requests,
                    vault_root=vault,
                    gate_path=gate,
                    python_executable=Path(sys.executable),
                )
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_last_install_failure_rolls_back_every_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault, wiki, gate = self.make_vault(root)
            originals = {wiki / "A.md": b"A-old", wiki / "B.md": b"B-old"}
            for target, data in originals.items():
                target.write_bytes(data)
            requests = [
                writer.WikiWriteRequest(target, target.stem.encode(), sha(data))
                for target, data in originals.items()
            ]
            real_install = writer._install_prepared
            count = 0

            def fail_second(prepared):
                nonlocal count
                count += 1
                if count == 2:
                    raise OSError("injected second install failure")
                return real_install(prepared)

            with mock.patch.object(writer, "_install_prepared", side_effect=fail_second):
                with self.assertRaises(writer.WikiWriteBatchInstallError):
                    writer.gated_atomic_batch_replace(
                        requests,
                        vault_root=vault,
                        gate_path=gate,
                        python_executable=Path(sys.executable),
                    )
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)
            self.assertFalse(list(wiki.glob("*.wiki-write-rollback.tmp")))
            self.assertFalse(list(wiki.glob(".wiki-write-batch-*.journal.json")))
            self.assertFalse(list(wiki.glob(".*.wiki-candidate-apply.lock")))


if __name__ == "__main__":
    unittest.main()
