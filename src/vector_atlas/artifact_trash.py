"""Recoverable filesystem transaction for Shot capture artifacts."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Iterable, List, Tuple


class ArtifactTrash:
    """Move atlas-owned files aside, then either restore or permanently drop.

    Moves stay on the DB volume and are atomic. This gives the SQLite/JSON
    coordinator a rollback path that direct ``unlink`` cannot provide.
    """

    def __init__(self, atlas_dir: Path):
        self.base = Path(atlas_dir).resolve()
        self.trash_root = self.base / ".shot_surgery_trash"
        self.root = (
            self.trash_root / uuid.uuid4().hex
        )
        self.moves: List[Tuple[Path, Path]] = []
        self.original_dirs = set()

    @property
    def count(self) -> int:
        return len(self.moves)

    def stage(self, paths: Iterable[Path]) -> int:
        seen = set()
        try:
            self._validate_trash_root()
            for raw in paths:
                candidate = Path(raw)
                candidate = (
                    candidate if candidate.is_absolute()
                    else self.base / candidate
                ).absolute()
                try:
                    # The directory entry and symlink target must both remain
                    # inside the atlas; moving either outside is forbidden.
                    candidate = self._validated_inside(candidate)
                    relative = candidate.relative_to(self.base)
                except (ValueError, OSError):
                    continue
                key = str(candidate).casefold()
                if key in seen or not candidate.is_file():
                    continue
                seen.add(key)
                staged = self.root / relative
                staged.parent.mkdir(parents=True, exist_ok=True)
                # Re-check after mkdir: an existing junction or a concurrently
                # swapped parent must never redirect the transaction outside.
                self._validate_trash_root()
                staged = self._validated_inside(staged)
                candidate.replace(staged)
                self.moves.append((candidate, staged))
                self.original_dirs.add(candidate.parent)
        except OSError as error:
            try:
                self.rollback()
            except RuntimeError as rollback_error:
                raise RuntimeError(
                    "artifact staging failed: {}; rollback also failed: {}"
                    .format(error, rollback_error)
                ) from error
            raise RuntimeError(
                "artifact staging failed; no database rows were changed: {}"
                .format(error)
            ) from error
        return self.count

    def rollback(self) -> None:
        errors = []
        for original, staged in reversed(self.moves):
            try:
                original = self._validated_inside(original)
                staged = self._validated_inside(staged)
            except (ValueError, OSError) as error:
                errors.append("unsafe rollback path ({})".format(error))
                continue
            if not staged.exists():
                continue
            try:
                self._validated_inside(original.parent)
                original.parent.mkdir(parents=True, exist_ok=True)
                original = self._validated_inside(original)
                staged = self._validated_inside(staged)
                if original.exists():
                    raise OSError("original path was recreated")
                staged.replace(original)
            except OSError as error:
                errors.append("{} ({})".format(original, error))
        self._prune_quarantine()
        if errors:
            raise RuntimeError("; ".join(errors))

    def commit(self) -> List[str]:
        """Permanently clear staged files; return non-fatal cleanup warnings."""
        warnings = []
        for _original, staged in self.moves:
            try:
                self._validate_trash_root()
                staged = self._validated_inside(staged)
                if staged.is_file():
                    staged.unlink()
            except (ValueError, OSError) as error:
                # The live atlas is already consistent. Keep the quarantined
                # file recoverable and tell the caller about the cleanup husk.
                warnings.append(
                    "quarantined artifact cleanup failed: {} ({})".format(
                        staged, error
                    )
                )
        for directory in sorted(
            self.original_dirs, key=lambda value: len(value.parts), reverse=True
        ):
            # Match the established layout contract: remove the emptied
            # per-level folder, but keep its offline_shots container.
            try:
                directory = self._validated_inside(directory)
                directory.rmdir()
            except (ValueError, OSError):
                pass
        self._prune_quarantine()
        return warnings

    def _prune_quarantine(self) -> None:
        parents = {
            staged.parent
            for _original, staged in self.moves
        }
        parents.add(self.root)
        for directory in sorted(
            parents, key=lambda value: len(value.parts), reverse=True
        ):
            self._prune_empty_upwards(directory, self.trash_root.parent)

    def _prune_empty_upwards(self, directory: Path, stop: Path) -> None:
        current = directory
        while current != stop:
            try:
                current = self._validated_inside(current)
                current.rmdir()
            except (ValueError, OSError):
                break
            current = current.parent

    def _validate_trash_root(self) -> None:
        if self.trash_root.is_symlink() or (
            hasattr(self.trash_root, "is_junction")
            and self.trash_root.is_junction()
        ):
            raise OSError(
                "artifact quarantine root must not be a symlink or junction"
            )
        self._validated_inside(self.trash_root)
        self._validated_inside(self.root)

    def _validated_inside(self, path: Path) -> Path:
        """Return a lexical path only when its current target is atlas-owned."""
        candidate = Path(path).absolute()
        candidate.relative_to(self.base)
        candidate.resolve().relative_to(self.base)
        return candidate


def rollback_all(plans: Iterable[ArtifactTrash]) -> None:
    errors = []
    for plan in reversed(list(plans)):
        try:
            plan.rollback()
        except RuntimeError as error:
            errors.append(str(error))
    if errors:
        raise RuntimeError("; ".join(errors))


def commit_all(plans: Iterable[ArtifactTrash]) -> List[str]:
    warnings = []
    for plan in plans:
        warnings.extend(plan.commit())
    return warnings
