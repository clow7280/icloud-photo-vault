"""把 NAS 上 Photos 目录中的照片上传到 iCloud。"""

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from .db import Database, utcnow
from .source import PhotoSource, SourceError, UploadRejected

log = logging.getLogger(__name__)

# iCloud 照片能接收的常见格式。pyicloud 只确认网页接口支持 JPEG，其他格式被拒收时按拒收登记
UPLOAD_EXTENSIONS = frozenset({"jpg", "jpeg", "heic", "heif", "png", "mov", "mp4"})
# 连续这么多个文件上传失败时停止，避免会话过期或网络断开时逐个文件空转；被拒收不算失败
MAX_CONSECUTIVE_FAILURES = 5
# 可以选作上传来源的目录只列到第几层
DIR_DEPTH = 2


def _visible(name: str) -> bool:
    """跳过隐藏文件和 fnOS、群晖等系统生成的 @ 开头的目录。"""
    return not name.startswith((".", "@"))


def _same_dir(path: Path, other: Path) -> bool:
    # 容器里上传来源和备份目录是两个挂载点，路径不同但指向同一个目录，只能按文件系统比较
    try:
        return path.samefile(other)
    except OSError:
        return False


def candidate_dirs(upload_root: Path, backup_root: Path) -> list[str]:
    """可以选作上传来源的目录，相对 upload_root，只列前两层，不含隐藏目录和备份目录。"""
    found: list[str] = []

    def walk(directory: Path, depth: int) -> None:
        try:
            entries = sorted(e for e in directory.iterdir() if e.is_dir() and _visible(e.name))
        except OSError:
            return
        for entry in entries:
            if _same_dir(entry, backup_root):
                continue
            found.append(entry.relative_to(upload_root).as_posix())
            if depth < DIR_DEPTH:
                walk(entry, depth + 1)

    walk(upload_root, 1)
    return found


@dataclass(frozen=True)
class LocalFile:
    rel_path: str
    size: int
    mtime: int


@dataclass
class UploadPlan:
    todo: list[LocalFile]
    # 已经登记过、没有变化的文件数
    done: int
    # 按扩展名统计的不支持的文件数
    unsupported: dict[str, int]

    @property
    def todo_bytes(self) -> int:
        return sum(f.size for f in self.todo)


def plan_upload(db: Database, upload_root: Path, backup_root: Path, account_id: int, rel_dir: str) -> UploadPlan:
    """递归列出目录中要上传的文件。调用方负责确认 rel_dir 是 candidate_dirs 中的目录。"""
    with db.connect() as conn:
        known = {
            r["rel_path"]: (r["size"], r["mtime"])
            for r in conn.execute("SELECT rel_path, size, mtime FROM uploads WHERE account_id = ?", (account_id,))
        }
    todo: list[LocalFile] = []
    done = 0
    unsupported: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(upload_root / rel_dir):
        current = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if _visible(d) and not _same_dir(current / d, backup_root))
        for name in sorted(filenames):
            if not _visible(name):
                continue
            ext = Path(name).suffix.lstrip(".").lower()
            if ext not in UPLOAD_EXTENSIONS:
                key = ext or "无扩展名"
                unsupported[key] = unsupported.get(key, 0) + 1
                continue
            path = current / name
            try:
                st = path.stat()
            except OSError:
                continue
            item = LocalFile(path.relative_to(upload_root).as_posix(), st.st_size, int(st.st_mtime))
            if known.get(item.rel_path) == (item.size, item.mtime):
                done += 1
            else:
                todo.append(item)
    return UploadPlan(todo, done, unsupported)


@dataclass
class UploadReport:
    uploaded: int = 0
    duplicate: int = 0
    rejected: int = 0
    failed: int = 0
    # 连续失败而提前停止时，还没有尝试的文件数
    stopped_with: int = 0
    errors: list[str] = field(default_factory=list)


def _record(db: Database, account_id: int, item: LocalFile, result: str, record_name: str | None, error: str | None):
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO uploads (account_id, rel_path, size, mtime, result, record_name, error, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (account_id, rel_path) DO UPDATE SET
                size = excluded.size, mtime = excluded.mtime, result = excluded.result,
                record_name = excluded.record_name, error = excluded.error, created_at = excluded.created_at
            """,
            (account_id, item.rel_path, item.size, item.mtime, result, record_name, error, utcnow()),
        )


def upload_files(
    db: Database,
    upload_root: Path,
    timezone: ZoneInfo,
    account_id: int,
    source: PhotoSource,
    files: list[LocalFile],
    progress: Callable[..., None],
) -> UploadReport:
    report = UploadReport()
    streak = 0
    for index, item in enumerate(files):
        progress(f"已上传 {index} / {len(files)} 个文件", index, len(files), item.rel_path)
        path = upload_root / item.rel_path
        try:
            st = path.stat()
            if (st.st_size, int(st.st_mtime)) != (item.size, item.mtime):
                # 核对清单之后文件变了，按现在的内容上传和登记
                item = LocalFile(item.rel_path, st.st_size, int(st.st_mtime))
            result = source.upload(path, timezone)
        except UploadRejected as e:
            streak = 0
            report.rejected += 1
            report.errors.append(f"{item.rel_path}：{e}")
            log.warning("%s 被拒收：%s", item.rel_path, e)
            _record(db, account_id, item, "rejected", None, str(e))
            continue
        except (SourceError, OSError) as e:
            report.failed += 1
            report.errors.append(f"{item.rel_path}：{e}")
            log.warning("上传 %s 失败：%s", item.rel_path, e)
            streak += 1
            if streak >= MAX_CONSECUTIVE_FAILURES:
                report.stopped_with = len(files) - index - 1
                break
            continue
        streak = 0
        if result.duplicate:
            report.duplicate += 1
            _record(db, account_id, item, "duplicate", result.record_name, None)
        else:
            report.uploaded += 1
            _record(db, account_id, item, "uploaded", result.record_name, None)
    return report
