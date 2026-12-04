"""把 NAS 上 Default Photos 目录中的照片上传到 iCloud。"""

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
# 扩展名对应的、按文件头识别出来可以上传的实际格式。照片扩展名之间可以互换，照片和视频不能互换
_IMAGE_KINDS = frozenset({"JPEG", "PNG", "HEIF"})
ACCEPTED_KINDS = {ext: _IMAGE_KINDS for ext in ("jpg", "jpeg", "heic", "heif", "png")} | {
    ext: frozenset({"视频"}) for ext in ("mov", "mp4")
}
_HEIF_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1"}
# 老的 QuickTime 文件不一定以 ftyp 开头，第一个盒子也可能是这些
_QUICKTIME_ATOMS = {b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"}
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


def sniff(path: Path) -> str:
    """按文件头判断文件的实际格式，返回给用户看的格式名。

    扩展名可能被改过，例如佳能 CR3 原片改成 .jpg 后，iCloud 会以无法转码为由拒收。
    """
    with path.open("rb") as fh:
        head = fh.read(16)
    if head.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    box = head[4:8]
    if box == b"ftyp":
        brand = head[8:12]
        if brand in _HEIF_BRANDS:
            return "HEIF"
        if brand == b"crx ":
            return "Canon CR3"
        if brand in (b"avif", b"avis"):
            return "AVIF"
        return "视频"
    if box in _QUICKTIME_ATOMS:
        return "视频"
    if head.startswith(b"FUJIFILMCCD-RAW"):
        return "Fujifilm RAF"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "Canon CR2" if head[8:10] == b"CR" else "TIFF 或 RAW"
    if head[:4] in (b"IIRO", b"IIU\x00"):
        return "RAW"
    return "无法识别的格式"


@dataclass(frozen=True)
class LocalFile:
    rel_path: str
    size: int
    mtime: int


@dataclass
class UploadPlan:
    todo: list[LocalFile]
    # 已经上传过或 iCloud 中已有、没有变化的文件数
    done: int
    # 按扩展名统计的不支持的文件数
    unsupported: dict[str, int]
    # 扩展名支持、实际格式不支持的文件数，键是“扩展名（实际是 格式）”
    mismatched: dict[str, int] = field(default_factory=dict)
    # 之前被 iCloud 拒收、没有变化的文件数，不再上传
    rejected_before: int = 0

    @property
    def skipped(self) -> dict[str, int]:
        """跳过的文件按原因合计，给界面和任务结果用。"""
        return self.unsupported | self.mismatched

    @property
    def unsupported_total(self) -> int:
        return sum(self.skipped.values())

    @property
    def todo_bytes(self) -> int:
        return sum(f.size for f in self.todo)


def plan_upload(db: Database, upload_root: Path, backup_root: Path, account_id: int, rel_dir: str) -> UploadPlan:
    """递归列出目录中要上传的文件。调用方负责确认 rel_dir 是 candidate_dirs 中的目录。

    已经上传过的文件不再读文件头，NAS 的机械盘上逐个打开文件很慢。
    """
    with db.connect() as conn:
        known = {
            r["rel_path"]: (r["size"], r["mtime"], r["result"])
            for r in conn.execute(
                "SELECT rel_path, size, mtime, result FROM uploads WHERE account_id = ?", (account_id,)
            )
        }
    plan = UploadPlan([], 0, {})
    unsupported = plan.unsupported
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
                item = LocalFile(path.relative_to(upload_root).as_posix(), st.st_size, int(st.st_mtime))
                size, mtime, result = known.get(item.rel_path, (None, None, None))
                unchanged = (size, mtime) == (item.size, item.mtime)
                if unchanged and result in ("uploaded", "duplicate"):
                    plan.done += 1
                    continue
                kind = sniff(path)
            except OSError:
                continue
            if kind not in ACCEPTED_KINDS[ext]:
                key = f"{ext}（实际是 {kind}）"
                plan.mismatched[key] = plan.mismatched.get(key, 0) + 1
            elif unchanged and result == "rejected":
                plan.rejected_before += 1
            else:
                plan.todo.append(item)
    return plan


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
