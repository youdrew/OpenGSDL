"""Image completion and relocation rules shared by encoders and read-only UIs.

A model name is metadata, never proof of an image vector. Workers may carry
an explicit, capture-version-bound receipt from the cloud plan instead.
No reader migrates a database or checks thousands of files during map polling.
"""
from pathlib import Path, PurePosixPath


def local_encoded_sql(alias="shots"):
    return "(typeof({0}.img_vec)='blob' AND length({0}.img_vec)>0)".format(alias)


def encoded_sql(conn, alias="shots", *, cloud=True):
    local = local_encoded_sql(alias)
    if not cloud or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='cloud_image_receipts'").fetchone():
        return local
    return ("({local} OR EXISTS (SELECT 1 FROM cloud_image_receipts cir "
            "WHERE cir.shot_id={a}.shot_id AND cir.created_at={a}.created_at "
            "AND cir.full_path={a}.full_path AND {a}.stale=0))").format(
                local=local, a=alias)


def display_status(previous, shots, captured, encoded):
    """Image-stage status; stale/error must never be hidden by old vectors."""
    if previous in ("stale", "error"):
        return previous
    if shots and encoded == shots:
        return "encoded"
    return "captured" if captured else "pending"


def block_image_counts(conn):
    return conn.execute(
        "SELECT b.level_name, b.status, COUNT(s.shot_id) AS n, "
        "SUM(CASE WHEN s.full_path IS NOT NULL AND s.full_path<>'' THEN 1 ELSE 0 END) AS cap, "
        "SUM(CASE WHEN " + encoded_sql(conn, "s") + " THEN 1 ELSE 0 END) AS enc "
        "FROM blocks b LEFT JOIN shots s ON s.level_name=b.level_name AND s.stale=0 "
        "GROUP BY b.level_name")


def update_level_statuses(levels):
    for level in levels:
        level["status"] = display_status(
            level["status"], level["capture_shots"], level["cap"], level["enc"])


def resolve_image_path(recorded, db_path):
    """Resolve only the SAME world-relative image, never a basename search.

    Old absolute project/drive paths can move to the current world's root.
    Ambiguous copies, other worlds, traversal and network paths fail closed.
    Returns (existing Path or None, reason). Does not write paths or images.
    """
    if not recorded:
        return None, "no_path"
    raw = str(recorded).replace("\\", "/")
    parts = PurePosixPath(raw).parts
    if raw.startswith("//") or ".." in parts:
        return None, "unsafe_path"
    root = Path(db_path).resolve().parent
    lower = [p.lower() for p in parts]
    marker = ["saved", "neuromap", "vector_atlas"]
    starts = [i for i in range(len(parts)-2) if lower[i:i+3] == marker]
    relative = None
    if starts:
        tail = parts[starts[-1]+3:]
        if len(tail) < 3 or tail[0].lower() != root.name.lower():
            return None, "different_world"
        relative = tail[1:]
    elif not PurePosixPath(raw).is_absolute() and not (len(raw)>1 and raw[1]==":"):
        relative = parts
    original = Path(raw)
    if relative is None:
        return (original, "recorded") if original.is_file() else (None, "missing")
    if (not relative or relative[0] not in ("shots", "offline_shots")
            or any(":" in p for p in relative)):
        return None, "unsafe_path"
    candidate = root.joinpath(*relative).resolve()
    if root not in candidate.parents:
        return None, "unsafe_path"
    if candidate.is_file():
        if original.is_file() and original.resolve() != candidate:
            return None, "ambiguous_copies"
        return candidate, "recorded" if original.resolve() == candidate else "relocated"
    return (original, "recorded") if original.is_file() else (None, "missing")


class IncompleteEncoding(RuntimeError):
    """A finished job with unresolved images, distinct from success or crash."""


def require_complete(report):
    if report.get("unresolved", 0) or report.get("deferred", 0):
        raise IncompleteEncoding(
            "图像编码未全部完成：成功 {encoded}；未解决 {unresolved}；"
            "限额留待下次 {deferred}。详见本次编码汇总。".format(**report))
