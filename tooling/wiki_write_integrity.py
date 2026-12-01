#!/usr/bin/env python3
"""Vault-owned, fail-closed Wiki write primitives for every local writer.

``gated_atomic_replace`` owns the complete mutation boundary for one target.
``gated_atomic_batch_replace`` extends the same boundary to a set of targets:

1. normalize and sort every target, then acquire every canonical target lock;
2. compare every live source with its caller-supplied base SHA256;
3. stage every candidate, original rollback copy, and approval by exact bytes;
4. gate every staged candidate, then compare every live source a second time;
5. write a recovery journal, install all candidates, and verify exact bytes;
6. on an install failure, restore and verify every original state before locks
   are released. If rollback cannot be proved, the journal, rollback material,
   and all locks are deliberately retained for manual recovery.

The lock filename/schema intentionally matches ``wiki_candidate_apply.py`` so
reviewed bundle appliers and every local producer contend on the same target
identity. A crash leaves a lock artifact and therefore fails closed; this
module never guesses that an existing lock is stale or deletes it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator
from uuid import uuid4


LOCK_SCHEMA = "wiki-candidate-target-lock/v1"
LOCK_SUFFIX = ".wiki-candidate-apply.lock"
BATCH_JOURNAL_SCHEMA = "wiki-write-batch-journal/v1"
ALLOWED_GATE_EXIT_CODES = frozenset({0, 2})
from runtime_paths import vault_root
DEFAULT_VAULT_ROOT = vault_root()
DEFAULT_GATE_PATH = Path(__file__).resolve().parent / "wiki_write_gate.py"
FAMILY_JOURNAL_RELATIVE_PATH = "personal/journal/J-家庭日记.md"
DEFAULT_FAMILY_JOURNAL_GATE_PATH = (
    Path(__file__).resolve().parent / "family_journal_write_gate.py"
)
PERSONAL_JOURNAL_TARGET_RE = re.compile(
    r"^personal/journal/(?:J-个人日记(?:-20[0-9]{2}(?:0[1-9]|1[0-2]))?|行业八卦-20[0-9]{2}Q[1-4])\.md$"
)
DEFAULT_PERSONAL_JOURNAL_GATE_PATH = (
    Path(__file__).resolve().parent / "personal_journal_write_gate.py"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class WikiWriteError(RuntimeError):
    """Base mutation error; subclasses distinguish the retained write outcome."""


class WikiWriteCommittedCleanupError(WikiWriteError):
    """Candidate bytes were verified installed, but cleanup did not complete."""

    def __init__(self, receipts: list[WikiWriteReceipt], failures: list[str]):
        self.receipts = tuple(receipts)
        self.failures = tuple(failures)
        super().__init__("written candidates must not be blindly retried: " + "; ".join(failures))


class WikiWriteConflict(WikiWriteError):
    """The live target no longer matches the caller's base snapshot."""


class WikiWriteLockTimeout(WikiWriteError):
    """Another process owns, or may own, the canonical target lock."""


class WikiWriteLockIntegrityError(WikiWriteError):
    """The lock identity changed or could not be released safely."""


class WikiWriteGateRejected(WikiWriteError):
    """The canonical Wiki gate did not allow the exact candidate bytes."""


class WikiWriteVerificationError(WikiWriteError):
    """The installed target bytes do not match the gated candidate bytes."""


class WikiWriteBatchInstallError(WikiWriteError):
    """A batch install failed after every candidate passed its safety checks."""


class WikiWriteRollbackError(WikiWriteError):
    """A failed batch install could not be rolled back and verified."""

    def __init__(self, journal_path: Path, failures: list[str]):
        self.journal_path = Path(journal_path)
        self.failures = tuple(failures)
        super().__init__(
            "batch rollback could not be proved; journal and locks retained: "
            f"{self.journal_path}: {'; '.join(failures)}"
        )


@dataclass(frozen=True)
class WikiWriteReceipt:
    target: str
    base_sha256: str | None
    candidate_sha256: str
    written_sha256: str
    bytes_written: int
    gate_exit_code: int
    lock_path: str
    review_approval_sha256: str | None


@dataclass(frozen=True)
class WikiWriteRequest:
    """One exact full-page mutation inside a batch transaction."""

    target: Path
    candidate_bytes: bytes
    expected_base_sha256: str | None
    review_approval_file: Path | None = None


@dataclass(frozen=True)
class _OwnedTargetLock:
    target: Path
    lock_path: Path
    payload_sha256: str


@dataclass
class _PreparedWrite:
    request: WikiWriteRequest
    target: Path
    relative_target: str
    candidate_sha256: str
    candidate_stage: Path
    rollback_stage: Path
    approval_stage: Path | None = None
    approval_sha256: str | None = None
    base_exists: bool = False
    base_bytes: bytes = b""
    base_sha256: str | None = None
    gate_exit_code: int | None = None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def target_lock_path(target: Path) -> Path:
    resolved = Path(target).resolve(strict=False)
    return resolved.with_name(f".{resolved.name}{LOCK_SUFFIX}")


def _lock_payload(target: Path, *, transaction_id: str | None = None) -> bytes:
    return json.dumps(
        {
            "schema": LOCK_SCHEMA,
            "transaction_id": transaction_id or uuid4().hex,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "protected_path": str(Path(target).resolve(strict=False)),
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")


def _lock_summary(lock_path: Path) -> str:
    try:
        raw = lock_path.read_bytes()
    except OSError as exc:
        return f"unreadable:{type(exc).__name__}:{exc}"
    try:
        payload = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeError, json.JSONDecodeError):
        return f"invalid-json sha256={sha256_bytes(raw)}"
    if not isinstance(payload, dict):
        return f"invalid-root sha256={sha256_bytes(raw)}"
    return (
        f"schema={payload.get('schema')} pid={payload.get('pid')} "
        f"host={payload.get('host')} created_at={payload.get('created_at')}"
    )


def _release_owned_lock(lock_path: Path, expected_sha256: str) -> None:
    claimed = lock_path.with_name(f".{lock_path.name}.{uuid4().hex}.release")
    try:
        os.replace(lock_path, claimed)
    except FileNotFoundError as exc:
        raise WikiWriteLockIntegrityError(
            f"target lock disappeared before release: {lock_path}"
        ) from exc
    except OSError as exc:
        raise WikiWriteLockIntegrityError(
            f"cannot claim target lock for release: {lock_path}: {exc}"
        ) from exc

    actual_sha256 = sha256_file(claimed)
    if actual_sha256 != expected_sha256:
        try:
            os.link(claimed, lock_path)
        except OSError:
            pass
        raise WikiWriteLockIntegrityError(
            "target lock identity changed; foreign artifact preserved: "
            f"{claimed}: expected={expected_sha256} actual={actual_sha256}"
        )
    try:
        claimed.unlink()
    except OSError as exc:
        raise WikiWriteLockIntegrityError(
            f"owned target lock release artifact preserved: {claimed}: {exc}"
        ) from exc


def _acquire_target_lock(
    target: Path,
    *,
    timeout_seconds: float,
    poll_seconds: float,
    transaction_id: str | None = None,
) -> _OwnedTargetLock:
    if timeout_seconds < 0:
        raise ValueError("timeout_seconds must be >= 0")
    if poll_seconds <= 0:
        raise ValueError("poll_seconds must be > 0")

    target = Path(target).resolve(strict=False)
    lock_path = target_lock_path(target)
    payload = _lock_payload(target, transaction_id=transaction_id)
    payload_sha256 = sha256_bytes(payload)
    deadline = time.monotonic() + timeout_seconds

    while True:
        try:
            with lock_path.open("xb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            return _OwnedTargetLock(target, lock_path, payload_sha256)
        except FileExistsError as exc:
            if time.monotonic() >= deadline:
                raise WikiWriteLockTimeout(
                    f"target lock is already held; no write attempted: {lock_path}; "
                    f"owner={_lock_summary(lock_path)}"
                ) from exc
            time.sleep(min(poll_seconds, max(0.0, deadline - time.monotonic())))
        except OSError as exc:
            raise WikiWriteLockTimeout(
                f"cannot acquire target lock; no write attempted: {lock_path}: {exc}"
            ) from exc


@contextmanager
def target_write_lock(
    target: Path,
    *,
    timeout_seconds: float = 0.0,
    poll_seconds: float = 0.05,
) -> Iterator[Path]:
    """Acquire the canonical create-exclusive per-target lock.

    Existing locks are never removed automatically.  The same lock filename is
    used by the reviewed Wiki candidate applier, so both writer families contend
    on one cross-process/cross-session filesystem identity.
    """

    lease = _acquire_target_lock(
        target,
        timeout_seconds=timeout_seconds,
        poll_seconds=poll_seconds,
    )

    inner_error = False
    try:
        yield lease.lock_path
    except BaseException:
        inner_error = True
        raise
    finally:
        try:
            _release_owned_lock(lease.lock_path, lease.payload_sha256)
        except WikiWriteLockIntegrityError:
            if not inner_error:
                raise


def _validate_target(target: Path, vault_root: Path) -> tuple[Path, Path, str]:
    vault = Path(vault_root).resolve(strict=True)
    target = Path(target)
    if target.suffix.lower() != ".md":
        raise WikiWriteError(f"Wiki target must be Markdown: {target}")
    if target.is_symlink():
        raise WikiWriteError(f"Wiki target must not be a symlink: {target}")
    resolved = target.resolve(strict=False)
    try:
        relative_path = resolved.relative_to(vault)
    except ValueError as exc:
        raise WikiWriteError(f"governed target resolves outside canonical vault: {resolved}") from exc
    wiki_dir = (vault / "wiki").resolve(strict=True)
    relative = relative_path.as_posix()
    if resolved.parent != wiki_dir:
        raise WikiWriteError(f"target must be directly under canonical wiki directory: {resolved}")
    return resolved, vault, relative


def _production_gate_for_relative(relative: str) -> Path:
    return DEFAULT_GATE_PATH


def _read_base_state(target: Path) -> tuple[bool, bytes, str | None]:
    if target.is_symlink():
        raise WikiWriteConflict(f"Wiki target became a symlink: {target}")
    try:
        data = target.read_bytes()
    except FileNotFoundError:
        return False, b"", None
    except OSError as exc:
        raise WikiWriteConflict(f"cannot read Wiki target: {target}: {exc}") from exc
    return True, data, sha256_bytes(data)


def _assert_base(
    target: Path,
    expected_base_sha256: str | None,
    *,
    phase: str,
) -> tuple[bool, bytes, str | None]:
    exists, data, actual = _read_base_state(target)
    if expected_base_sha256 is None:
        if exists:
            raise WikiWriteConflict(
                f"Wiki target appeared {phase}; no write attempted: {target}: actual={actual}"
            )
        return exists, data, actual
    if not _SHA256_RE.fullmatch(expected_base_sha256):
        raise ValueError("expected_base_sha256 must be a lowercase SHA256 or None")
    if not exists or actual != expected_base_sha256:
        raise WikiWriteConflict(
            f"Wiki base SHA256 changed {phase}; no write attempted: {target}: "
            f"expected={expected_base_sha256} actual={actual}"
        )
    return exists, data, actual


def _write_stage(path: Path, data: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _cleanup_owned_stage(path: Path, expected_sha256: str) -> None:
    if not path.exists():
        return
    if path.is_symlink() or not path.is_file():
        return
    try:
        actual = sha256_file(path)
    except OSError:
        return
    if actual != expected_sha256:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _run_gate(
    *,
    gate_path: Path,
    python_executable: Path,
    relative_target: str,
    staged_candidate: Path,
    staged_review_approval: Path | None,
    timeout_seconds: float,
) -> tuple[int, str]:
    try:
        gate = Path(gate_path).resolve(strict=True)
        command = [
            str(python_executable),
            str(gate),
            "--path",
            relative_target,
            "--content-file",
            str(staged_candidate),
        ]
        if staged_review_approval is not None:
            command.extend(["--review-approval-file", str(staged_review_approval)])
        completed = subprocess.run(
            command,
            capture_output=True,
            text=False,
            timeout=timeout_seconds,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WikiWriteGateRejected(
            f"canonical Wiki gate failed to execute; no write attempted: {gate_path}: {exc}"
        ) from exc
    detail_bytes = (completed.stdout or b"") + (completed.stderr or b"")
    detail = detail_bytes.decode("utf-8", errors="replace").strip()[-1000:]
    if completed.returncode not in ALLOWED_GATE_EXIT_CODES:
        raise WikiWriteGateRejected(
            f"canonical Wiki gate rejected exact candidate bytes: exit={completed.returncode}: {detail}"
        )
    return completed.returncode, detail


def _normalized_target_key(target: Path) -> str:
    normalized = os.path.normcase(os.path.normpath(str(Path(target).resolve(strict=False))))
    return normalized.casefold()


def _install_prepared(prepared: _PreparedWrite) -> None:
    if prepared.base_exists:
        os.replace(prepared.candidate_stage, prepared.target)
    else:
        try:
            os.link(prepared.candidate_stage, prepared.target)
        except FileExistsError as exc:
            raise WikiWriteConflict(
                f"Wiki target appeared at atomic create: {prepared.target}"
            ) from exc
        prepared.candidate_stage.unlink()

    written = prepared.target.read_bytes()
    actual = sha256_bytes(written)
    if written != prepared.request.candidate_bytes:
        raise WikiWriteVerificationError(
            f"post-write exact-byte verification failed: {prepared.target}: "
            f"expected={prepared.candidate_sha256} actual={actual}"
        )


def _restore_prepared(prepared: _PreparedWrite) -> None:
    """Restore and prove one original state without overwriting unknown bytes."""

    exists, live_bytes, actual = _read_base_state(prepared.target)
    if prepared.base_exists:
        if exists and live_bytes == prepared.base_bytes:
            return
        if exists and live_bytes != prepared.request.candidate_bytes:
            raise WikiWriteVerificationError(
                f"rollback refused to overwrite unknown bytes: {prepared.target}: actual={actual}"
            )
        if not prepared.rollback_stage.is_file() or prepared.rollback_stage.is_symlink():
            raise WikiWriteVerificationError(
                f"rollback material is unavailable: {prepared.rollback_stage}"
            )
        rollback_bytes = prepared.rollback_stage.read_bytes()
        if rollback_bytes != prepared.base_bytes:
            raise WikiWriteVerificationError(
                f"rollback material hash mismatch: {prepared.rollback_stage}"
            )
        restore_stage = prepared.target.with_name(
            f".{prepared.target.name}.{uuid4().hex}.wiki-write-restore.tmp"
        )
        restore_sha256 = sha256_bytes(rollback_bytes)
        try:
            _write_stage(restore_stage, rollback_bytes)
            if sha256_file(restore_stage) != restore_sha256:
                raise WikiWriteVerificationError(
                    f"rollback restore stage hash mismatch: {restore_stage}"
                )
            os.replace(restore_stage, prepared.target)
        finally:
            _cleanup_owned_stage(restore_stage, restore_sha256)
        restored_exists, restored_bytes, _restored_sha = _read_base_state(prepared.target)
        if not restored_exists or restored_bytes != prepared.base_bytes:
            raise WikiWriteVerificationError(
                f"rollback exact-byte verification failed: {prepared.target}"
            )
        return

    if not exists:
        return
    if live_bytes != prepared.request.candidate_bytes:
        raise WikiWriteVerificationError(
            f"rollback refused to delete unknown new-page bytes: {prepared.target}: actual={actual}"
        )
    prepared.target.unlink()
    restored_exists, _restored_bytes, _restored_sha = _read_base_state(prepared.target)
    if restored_exists:
        raise WikiWriteVerificationError(
            f"rollback could not prove missing target state: {prepared.target}"
        )


def _cleanup_prepared(prepared: _PreparedWrite) -> None:
    _cleanup_owned_stage(prepared.candidate_stage, prepared.candidate_sha256)
    if prepared.base_exists and prepared.base_sha256 is not None:
        _cleanup_owned_stage(prepared.rollback_stage, prepared.base_sha256)
    if prepared.approval_stage is not None and prepared.approval_sha256 is not None:
        _cleanup_owned_stage(prepared.approval_stage, prepared.approval_sha256)


def _batch_journal_bytes(
    transaction_id: str,
    prepared: list[_PreparedWrite],
    leases: list[_OwnedTargetLock],
) -> bytes:
    locks = {str(lease.target): str(lease.lock_path) for lease in leases}
    payload = {
        "schema": BATCH_JOURNAL_SCHEMA,
        "transaction_id": transaction_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "state": "prepared-before-install",
        "targets": [
            {
                "target": str(item.target),
                "relative_target": item.relative_target,
                "base_existed": item.base_exists,
                "base_sha256": item.base_sha256,
                "candidate_sha256": item.candidate_sha256,
                "candidate_stage": str(item.candidate_stage),
                "rollback_stage": str(item.rollback_stage) if item.base_exists else None,
                "approval_stage": str(item.approval_stage) if item.approval_stage else None,
                "approval_sha256": item.approval_sha256,
                "lock_path": locks[str(item.target)],
            }
            for item in prepared
        ],
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )


def gated_atomic_batch_replace(
    requests: Iterable[WikiWriteRequest],
    *,
    vault_root: Path,
    gate_path: Path,
    python_executable: Path | None = None,
    lock_timeout_seconds: float = 0.0,
    gate_timeout_seconds: float = 120.0,
) -> list[WikiWriteReceipt]:
    """Gate and transactionally install exact full-page candidates.

    All normalized targets are locked in deterministic order and remain locked
    through both complete-set CAS passes, every gate invocation, installation,
    verification, and any rollback. ``expected_base_sha256=None`` requires a
    missing target. The function returns receipts in normalized target order.

    If installation fails, every original byte sequence or missing state is
    restored and verified. An unprovable rollback raises
    :class:`WikiWriteRollbackError` while deliberately retaining the durable
    journal, rollback stages, candidate stages, and all batch locks.
    """

    request_list = list(requests)
    if not request_list:
        return []
    if gate_timeout_seconds <= 0:
        raise ValueError("gate_timeout_seconds must be > 0")
    if lock_timeout_seconds < 0:
        raise ValueError("lock_timeout_seconds must be >= 0")

    vault = Path(vault_root).resolve(strict=True)
    python_executable = Path(python_executable or sys.executable)
    transaction_id = uuid4().hex
    prepared: list[_PreparedWrite] = []
    seen: dict[str, Path] = {}
    for request in request_list:
        if not isinstance(request, WikiWriteRequest):
            raise TypeError("requests must contain WikiWriteRequest values")
        if type(request.candidate_bytes) is not bytes:
            raise TypeError("candidate_bytes must be immutable bytes")
        if request.expected_base_sha256 is not None and not _SHA256_RE.fullmatch(
            request.expected_base_sha256
        ):
            raise ValueError("expected_base_sha256 must be a lowercase SHA256 or None")
        target, _validated_vault, relative_target = _validate_target(request.target, vault)
        key = _normalized_target_key(target)
        if key in seen:
            raise WikiWriteError(
                f"duplicate normalized batch target: {target}; first={seen[key]}"
            )
        seen[key] = target
        nonce = uuid4().hex
        prepared.append(
            _PreparedWrite(
                request=request,
                target=target,
                relative_target=relative_target,
                candidate_sha256=sha256_bytes(request.candidate_bytes),
                candidate_stage=target.with_name(
                    f".{target.name}.{nonce}.wiki-write.tmp"
                ),
                rollback_stage=target.with_name(
                    f".{target.name}.{nonce}.wiki-write-rollback.tmp"
                ),
            )
        )
    prepared.sort(key=lambda item: _normalized_target_key(item.target))

    leases: list[_OwnedTargetLock] = []
    preserve_recovery = False
    journal_path = (vault / "wiki") / f".wiki-write-batch-{transaction_id}.journal.json"
    journal_sha256: str | None = None
    receipts: list[WikiWriteReceipt] | None = None
    try:
        for item in prepared:
            leases.append(
                _acquire_target_lock(
                    item.target,
                    timeout_seconds=lock_timeout_seconds,
                    poll_seconds=0.05,
                    transaction_id=transaction_id,
                )
            )

        # First complete-set CAS precedes every stage and gate.
        for item in prepared:
            exists, base_bytes, base_sha256 = _assert_base(
                item.target,
                item.request.expected_base_sha256,
                phase="before batch staging",
            )
            item.base_exists = exists
            item.base_bytes = base_bytes
            item.base_sha256 = base_sha256

        for item in prepared:
            _write_stage(item.candidate_stage, item.request.candidate_bytes)
            if sha256_file(item.candidate_stage) != item.candidate_sha256:
                raise WikiWriteVerificationError(
                    f"staged Wiki candidate hash mismatch: {item.candidate_stage}"
                )
            if item.base_exists:
                _write_stage(item.rollback_stage, item.base_bytes)
                if sha256_file(item.rollback_stage) != item.base_sha256:
                    raise WikiWriteVerificationError(
                        f"staged rollback hash mismatch: {item.rollback_stage}"
                    )
            if item.request.review_approval_file is not None:
                approval_source = Path(item.request.review_approval_file)
                if approval_source.is_symlink():
                    raise WikiWriteGateRejected(
                        f"review approval must not be a symlink: {approval_source}"
                    )
                try:
                    approval_bytes = approval_source.read_bytes()
                except OSError as exc:
                    raise WikiWriteGateRejected(
                        f"review approval is unreadable: {approval_source}: {exc}"
                    ) from exc
                item.approval_sha256 = sha256_bytes(approval_bytes)
                item.approval_stage = item.target.with_name(
                    f".{item.target.name}.{uuid4().hex}.wiki-write-approval.tmp"
                )
                _write_stage(item.approval_stage, approval_bytes)
                if sha256_file(item.approval_stage) != item.approval_sha256:
                    raise WikiWriteVerificationError(
                        f"captured review approval hash mismatch: {item.approval_stage}"
                    )

        for item in prepared:
            item.gate_exit_code, _gate_detail = _run_gate(
                gate_path=gate_path,
                python_executable=python_executable,
                relative_target=item.relative_target,
                staged_candidate=item.candidate_stage,
                staged_review_approval=item.approval_stage,
                timeout_seconds=gate_timeout_seconds,
            )

        # Second complete-set CAS happens only after every gate has allowed.
        for item in prepared:
            _assert_base(
                item.target,
                item.request.expected_base_sha256,
                phase="while batch gates were running",
            )
            if sha256_file(item.candidate_stage) != item.candidate_sha256:
                raise WikiWriteVerificationError(
                    f"gated Wiki candidate bytes changed before install: {item.candidate_stage}"
                )
            if item.approval_stage is not None and sha256_file(
                item.approval_stage
            ) != item.approval_sha256:
                raise WikiWriteVerificationError(
                    f"captured review approval bytes changed while gates ran: "
                    f"{item.approval_stage}"
                )

        journal_bytes = _batch_journal_bytes(transaction_id, prepared, leases)
        journal_sha256 = sha256_bytes(journal_bytes)
        _write_stage(journal_path, journal_bytes)
        if sha256_file(journal_path) != journal_sha256:
            raise WikiWriteVerificationError(
                f"batch recovery journal hash mismatch: {journal_path}"
            )

        try:
            for item in prepared:
                _install_prepared(item)
        except BaseException as install_exc:
            rollback_failures: list[str] = []
            for item in reversed(prepared):
                try:
                    _restore_prepared(item)
                except BaseException as rollback_exc:
                    rollback_failures.append(
                        f"{item.relative_target}: {type(rollback_exc).__name__}: {rollback_exc}"
                    )
            if rollback_failures:
                preserve_recovery = True
                raise WikiWriteRollbackError(journal_path, rollback_failures) from install_exc
            raise WikiWriteBatchInstallError(
                "batch install failed; every original state was restored and verified: "
                f"{type(install_exc).__name__}: {install_exc}"
            ) from install_exc

        lock_paths = {str(lease.target): str(lease.lock_path) for lease in leases}
        receipts = [
            WikiWriteReceipt(
                target=str(item.target),
                base_sha256=item.base_sha256,
                candidate_sha256=item.candidate_sha256,
                written_sha256=item.candidate_sha256,
                bytes_written=len(item.request.candidate_bytes),
                gate_exit_code=int(item.gate_exit_code),
                lock_path=lock_paths[str(item.target)],
                review_approval_sha256=item.approval_sha256,
            )
            for item in prepared
        ]
        return receipts
    finally:
        if not preserve_recovery:
            active_error = sys.exc_info()[0] is not None
            cleanup_errors: list[Exception] = []
            for item in prepared:
                try:
                    _cleanup_prepared(item)
                except (OSError, WikiWriteError) as exc:
                    cleanup_errors.append(exc)
            if journal_sha256 is not None:
                try:
                    _cleanup_owned_stage(journal_path, journal_sha256)
                except (OSError, WikiWriteError) as exc:
                    cleanup_errors.append(exc)
            for lease in reversed(leases):
                try:
                    _release_owned_lock(lease.lock_path, lease.payload_sha256)
                except (OSError, WikiWriteError) as exc:
                    cleanup_errors.append(exc)
            if cleanup_errors:
                if receipts is not None:
                    raise WikiWriteCommittedCleanupError(
                        receipts, [f"{type(exc).__name__}: {exc}" for exc in cleanup_errors]
                    ) from cleanup_errors[0]
                if not active_error:
                    raise cleanup_errors[0]


def gated_atomic_replace(
    target: Path,
    candidate_bytes: bytes,
    *,
    expected_base_sha256: str | None,
    vault_root: Path,
    gate_path: Path,
    review_approval_file: Path | None = None,
    python_executable: Path | None = None,
    lock_timeout_seconds: float = 0.0,
    gate_timeout_seconds: float = 120.0,
) -> WikiWriteReceipt:
    """Gate and atomically install one candidate via the batch-safe primitive."""

    receipts = gated_atomic_batch_replace(
        [
            WikiWriteRequest(
                target=target,
                candidate_bytes=candidate_bytes,
                expected_base_sha256=expected_base_sha256,
                review_approval_file=review_approval_file,
            )
        ],
        vault_root=vault_root,
        gate_path=gate_path,
        python_executable=python_executable,
        lock_timeout_seconds=lock_timeout_seconds,
        gate_timeout_seconds=gate_timeout_seconds,
    )
    return receipts[0]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Install one complete Wiki page or governed personal-journal candidate through the batch-safe shared "
            "target lock, base-SHA CAS, canonical gate, recovery journal, exact-byte "
            "atomic replace, and verified rollback boundary. Multi-page producers "
            "should import WikiWriteRequest and gated_atomic_batch_replace. The "
            "production CLI uses the configured Vault and its canonical "
            "gate, and the running Python interpreter; only the library API permits "
            "explicit dependency injection for tests."
        )
    )
    parser.add_argument("--target", required=True, type=Path, help="Absolute governed vault target path")
    parser.add_argument(
        "--candidate-file",
        required=True,
        type=Path,
        help="File containing the complete prospective page bytes",
    )
    base = parser.add_mutually_exclusive_group(required=True)
    base.add_argument("--base-sha256", help="SHA256 of the exact current target bytes")
    base.add_argument(
        "--expect-missing",
        action="store_true",
        help="Require that the target does not exist (atomic new-page create)",
    )
    parser.add_argument(
        "--review-approval-file",
        type=Path,
        help="Optional wiki-write-gate-review-v1 approval JSON; captured by exact bytes",
    )
    parser.add_argument("--lock-timeout-seconds", type=float, default=0.0)
    parser.add_argument("--gate-timeout-seconds", type=float, default=120.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI outcomes: 0 written; 2 rejected/restored; 5 written with cleanup
    failure; 6 rollback unproved. Nonzero never authorizes a blind retry:
    reconcile live target hashes, retained locks and journals first.
    """
    args = _build_parser().parse_args(argv)
    try:
        candidate_path = args.candidate_file.resolve(strict=True)
        target_path = args.target.resolve(strict=False)
        if candidate_path == target_path:
            raise WikiWriteError("candidate file must be separate from the live target")
        _validated_target, _vault, relative = _validate_target(
            target_path, DEFAULT_VAULT_ROOT
        )
        receipt = gated_atomic_replace(
            target_path,
            candidate_path.read_bytes(),
            expected_base_sha256=None if args.expect_missing else args.base_sha256,
            vault_root=DEFAULT_VAULT_ROOT,
            gate_path=_production_gate_for_relative(relative),
            review_approval_file=args.review_approval_file,
            python_executable=Path(sys.executable),
            lock_timeout_seconds=args.lock_timeout_seconds,
            gate_timeout_seconds=args.gate_timeout_seconds,
        )
    except WikiWriteCommittedCleanupError as exc:
        print(json.dumps({
            "status": "WRITTEN_CLEANUP_FAILED",
            "receipts": [asdict(receipt) for receipt in exc.receipts],
            "errors": exc.failures,
        }, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 5
    except WikiWriteRollbackError as exc:
        print(f"WRITE_STATE_UNKNOWN: {exc}", file=sys.stderr)
        return 6
    except (OSError, ValueError, WikiWriteError) as exc:
        print(f"BLOCKED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(asdict(receipt), ensure_ascii=False, sort_keys=True))
    return 0


__all__ = [
    "WikiWriteCommittedCleanupError",
    "WikiWriteBatchInstallError",
    "WikiWriteConflict",
    "WikiWriteError",
    "WikiWriteGateRejected",
    "WikiWriteLockIntegrityError",
    "WikiWriteLockTimeout",
    "WikiWriteReceipt",
    "WikiWriteRequest",
    "WikiWriteRollbackError",
    "WikiWriteVerificationError",
    "DEFAULT_FAMILY_JOURNAL_GATE_PATH",
    "DEFAULT_PERSONAL_JOURNAL_GATE_PATH",
    "FAMILY_JOURNAL_RELATIVE_PATH",
    "PERSONAL_JOURNAL_TARGET_RE",
    "gated_atomic_batch_replace",
    "gated_atomic_replace",
    "sha256_bytes",
    "target_lock_path",
    "target_write_lock",
]


if __name__ == "__main__":
    raise SystemExit(main())
