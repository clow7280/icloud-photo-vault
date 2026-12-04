"""把一个账号的 iCloud 照片增量备份到 NAS。"""

import hashlib
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .db import Database, utcnow
from .progress import Progress, no_progress
from .source import PhotoSource, RemoteAsset, RemoteVersion, SourceError

log = logging.getLogger(__name__)

UNKNOWN_MONTH = "unknown"
MAX_ERRORS_KEPT = 50
# 下载中断后等待几秒再接着下载，用完这些次数仍失败才算这张照片失败
RETRY_DELAYS = (5, 30)
# 每批照片共用一个数据库连接和事务
BATCH_SIZE = 100
# 增量同步往回多查的时间，接住晚几天才传到 iCloud 的照片
INCREMENTAL_OVERLAP = timedelta(days=30)


@dataclass
class SyncResult:
    full: bool = True
    listed: int = 0
    new_assets: int = 0
    downloaded: int = 0
    downloaded_bytes: int = 0
    gone: int = 0
    # 没有备份成功的照片数量；errors 只保留前面一部分说明
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    # 没有备份成功的照片中最早的拍摄日期，下次增量同步要从它往前查
    oldest_failed: datetime | None = None

    def add_error(self, message: str, taken_at: datetime | None = None) -> None:
        log.warning(message)
        self.failed += 1
        if len(self.errors) < MAX_ERRORS_KEPT:
            self.errors.append(message)
        if taken_at is not None and (self.oldest_failed is None or taken_at < self.oldest_failed):
            self.oldest_failed = taken_at


def incremental_from(started: datetime, result: SyncResult) -> datetime:
    """下次增量同步的分界线。没有拍摄日期的失败照片不影响分界线，留到全量同步重试。"""
    since = started - INCREMENTAL_OVERLAP
    # 失败的照片不再往前多查，一直失败时分界线才不会越退越早
    return since if result.oldest_failed is None else min(since, result.oldest_failed)


def _until(assets: Iterator[RemoteAsset], cutoff: datetime) -> Iterator[RemoteAsset]:
    """照片按拍摄日期从新到旧排列，遇到早于分界线的照片就停止。

    遇到第一张早于分界线的照片时，先看下一张有拍摄日期的照片确认顺序，再停止。
    发现顺序不对时不再提前停止，把剩下的照片都列完，以免漏掉新照片。
    """
    newest_first = True
    previous: datetime | None = None
    held: RemoteAsset | None = None
    for asset in assets:
        taken = asset.taken_at
        if taken is not None and previous is not None and taken > previous and newest_first:
            newest_first = False
            log.warning("iCloud 返回的照片不是按拍摄日期从新到旧排列，这次增量同步检查全部照片")
            if held is not None:
                yield held
                held = None
        if taken is not None:
            previous = taken
        if held is not None:
            if taken is not None:
                return
            # 确认顺序期间遇到的照片没有拍摄日期，留到全量同步
            continue
        if newest_first and held is None and taken is not None and taken < cutoff:
            held = asset
            continue
        yield asset


def month_key(taken_at: datetime | None, tz: ZoneInfo) -> str:
    if taken_at is None:
        return UNKNOWN_MONTH
    local = taken_at.astimezone(tz)
    return f"{local.year:04d}-{local.month:02d}"


def month_dir(month: str) -> str:
    return UNKNOWN_MONTH if month == UNKNOWN_MONTH else month.replace("-", "/")


def short_id(asset_id: str) -> str:
    return hashlib.sha1(asset_id.encode()).hexdigest()[:8]


def file_names(stem: str, asset: RemoteAsset) -> dict[str, str]:
    original = asset.versions["original"]
    original_name = f"{stem}.{original.ext}"
    names = {"original": original_name}
    for role, version in asset.versions.items():
        if role == "live":
            names[role] = f"{stem}.{version.ext}"
        elif role == "adjusted":
            names[role] = f"{stem}-adjusted.{version.ext}"
        elif role == "alternative":
            same_ext = version.ext.upper() == original.ext.upper()
            names[role] = f"{stem}-alternative.{version.ext}" if same_ext else f"{stem}.{version.ext}"
    if asset.xmp is not None:
        names["xmp"] = f"{original_name}.xmp"
    return names


def expected_roles(asset: RemoteAsset) -> list[str]:
    roles = list(asset.versions)
    if asset.xmp is not None:
        roles.append("xmp")
    return roles


def _path_taken(conn: sqlite3.Connection, account_id: int, account_dir: Path, asset_id: str, rel: str) -> bool:
    row = conn.execute(
        "SELECT asset_id FROM files WHERE account_id = ? AND rel_path = ?", (account_id, rel)
    ).fetchone()
    if row is not None:
        return row["asset_id"] != asset_id
    return (account_dir / rel).exists()


def assign_paths(
    conn: sqlite3.Connection, account_id: int, account_dir: Path, asset: RemoteAsset, month: str
) -> dict[str, str]:
    """给照片的每个文件分配相对账号目录的路径，已分配的路径保持不变。"""
    existing = {
        row["role"]: row["rel_path"]
        for row in conn.execute(
            "SELECT role, rel_path FROM files WHERE account_id = ? AND asset_id = ?",
            (account_id, asset.asset_id),
        )
    }
    if "original" in existing:
        original = Path(existing["original"])
        directory, stem = original.parent.as_posix(), original.stem
    else:
        directory, stem = month_dir(month), Path(asset.filename).stem
        candidates = file_names(stem, asset).values()
        if any(_path_taken(conn, account_id, account_dir, asset.asset_id, f"{directory}/{n}") for n in candidates):
            stem = f"{stem}_{short_id(asset.asset_id)}"
    return {
        role: existing.get(role, f"{directory}/{name}") for role, name in file_names(stem, asset).items()
    }


def _part_path(dest: Path) -> Path:
    return dest.with_name(f".{dest.name}.part")


def _finish(part: Path, dest: Path, taken_at: datetime | None) -> None:
    os.replace(part, dest)
    if taken_at is not None:
        ts = taken_at.timestamp()
        os.utime(dest, (ts, ts))


def fetch_version(
    source: PhotoSource, asset: RemoteAsset, role: str, version: RemoteVersion, dest: Path
) -> tuple[int, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = _part_path(dest)
    digest = hashlib.sha256()
    size = 0
    try:
        with open(part, "wb") as f:
            for delay in (*RETRY_DELAYS, None):
                try:
                    for chunk in source.download(asset, role, size):
                        f.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                    break
                except SourceError as e:
                    if not e.retryable or delay is None:
                        raise
                    log.info("%s 下载中断（%s），%d 秒后从第 %d 字节接着下载", dest.name, e, delay, size)
                    time.sleep(delay)
            f.flush()
            os.fsync(f.fileno())
        if size != version.size:
            raise SourceError(f"{dest.name} 大小不符：下载 {size} 字节，iCloud 记录 {version.size} 字节")
        _finish(part, dest, asset.taken_at)
    finally:
        part.unlink(missing_ok=True)
    return size, digest.hexdigest()


def write_xmp(content: bytes, dest: Path, taken_at: datetime | None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = _part_path(dest)
    try:
        with open(part, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        _finish(part, dest, taken_at)
    finally:
        part.unlink(missing_ok=True)


def _file_ok(row: sqlite3.Row | None, dest: Path) -> bool:
    if row is None or row["sha256"] is None:
        return False
    try:
        return dest.stat().st_size == row["size"]
    except FileNotFoundError:
        return False


def _save_file(
    conn: sqlite3.Connection,
    account_id: int,
    asset_id: str,
    role: str,
    rel: str,
    expected_size: int,
    checksum: str | None,
    size: int,
    sha256: str,
) -> None:
    conn.execute(
        """
        INSERT INTO files (account_id, asset_id, role, rel_path, expected_size, remote_checksum,
                           size, sha256, downloaded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (account_id, asset_id, role) DO UPDATE SET
            rel_path = excluded.rel_path, expected_size = excluded.expected_size,
            remote_checksum = excluded.remote_checksum, size = excluded.size,
            sha256 = excluded.sha256, downloaded_at = excluded.downloaded_at
        """,
        (account_id, asset_id, role, rel, expected_size, checksum, size, sha256, utcnow()),
    )


def _get_file(conn: sqlite3.Connection, account_id: int, asset_id: str, role: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM files WHERE account_id = ? AND asset_id = ? AND role = ?",
        (account_id, asset_id, role),
    ).fetchone()


def _upsert_asset(conn: sqlite3.Connection, account_id: int, asset: RemoteAsset, month: str, now: str) -> bool:
    exists = conn.execute(
        "SELECT 1 FROM assets WHERE account_id = ? AND asset_id = ?", (account_id, asset.asset_id)
    ).fetchone()
    conn.execute(
        """
        INSERT INTO assets (account_id, asset_id, record_name, change_tag, filename, item_type,
                            taken_at, month, size, roles, state, first_seen_at, last_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'in_icloud', ?, ?)
        ON CONFLICT (account_id, asset_id) DO UPDATE SET
            record_name = excluded.record_name, change_tag = excluded.change_tag,
            filename = excluded.filename, item_type = excluded.item_type,
            taken_at = excluded.taken_at, month = excluded.month, size = excluded.size,
            roles = excluded.roles, state = 'in_icloud', last_seen_at = excluded.last_seen_at,
            deleted_at = NULL
        """,
        (
            account_id,
            asset.asset_id,
            asset.record_name,
            asset.change_tag,
            asset.filename,
            asset.item_type,
            asset.taken_at.astimezone(UTC).isoformat(timespec="seconds") if asset.taken_at else None,
            month,
            asset.versions["original"].size,
            ",".join(expected_roles(asset)),
            now,
            now,
        ),
    )
    return exists is None


def backup_asset(
    conn: sqlite3.Connection, account_id: int, account_dir: Path, source: PhotoSource, asset: RemoteAsset, month: str
) -> tuple[int, int]:
    """下载这张照片缺少或已变化的文件，返回下载的文件数和字节数。

    写文件之前先提交，下载期间不占着数据库的写锁；文件写好后立即提交它的记录，
    以免中断后磁盘上留下没有记录的文件，下次被当成别的照片占用的文件名。
    """
    paths = assign_paths(conn, account_id, account_dir, asset, month)
    files = 0
    total = 0
    for role, version in asset.versions.items():
        rel = paths[role]
        dest = account_dir / rel
        row = _get_file(conn, account_id, asset.asset_id, role)
        if _file_ok(row, dest) and row["remote_checksum"] == version.checksum:
            continue
        conn.commit()
        size, sha = fetch_version(source, asset, role, version, dest)
        _save_file(conn, account_id, asset.asset_id, role, rel, version.size, version.checksum, size, sha)
        conn.commit()
        files += 1
        total += size
    if asset.xmp is not None:
        rel = paths["xmp"]
        dest = account_dir / rel
        sha = hashlib.sha256(asset.xmp).hexdigest()
        row = _get_file(conn, account_id, asset.asset_id, "xmp")
        if not (_file_ok(row, dest) and row["sha256"] == sha):
            conn.commit()
            write_xmp(asset.xmp, dest, asset.taken_at)
            _save_file(conn, account_id, asset.asset_id, "xmp", rel, len(asset.xmp), None, len(asset.xmp), sha)
            conn.commit()
    return files, total


def _take(assets: Iterator[RemoteAsset], n: int) -> tuple[list[RemoteAsset], Exception | None]:
    """取出最多 n 张照片；列举中途出错时，返回已经取到的照片和这个错误。"""
    batch: list[RemoteAsset] = []
    try:
        for asset in assets:
            batch.append(asset)
            if len(batch) == n:
                break
    except Exception as e:  # noqa: BLE001 调用方处理完已取到的照片后会原样抛出
        return batch, e
    return batch, None


def sync_account(
    db: Database,
    backup_root: Path,
    tz: ZoneInfo,
    account: sqlite3.Row,
    source: PhotoSource,
    progress: Progress = no_progress,
    full: bool = True,
) -> SyncResult:
    """下载缺少的文件。

    全量同步列出账号的全部照片，并标记在 iCloud 中已经不存在的照片；
    增量同步只检查分界线以后拍摄的照片，账号还没有分界线时按全量同步执行。
    """
    cutoff = None
    if not full and account["incremental_from"]:
        cutoff = datetime.fromisoformat(account["incremental_from"])
    result = SyncResult(full=cutoff is None)
    account_id = account["id"]
    account_dir = backup_root / account["name"]
    account_dir.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    now = utcnow()
    # 先查总数，进度才有分母；查不到时照常同步。存储空间顺便一起查，查到的结果用一个连接写入
    count = usage = None
    try:
        count = source.count()
    except SourceError as e:
        log.warning("%s 查询照片数量失败：%s", account["name"], e)
    try:
        usage = source.storage()
    except SourceError as e:
        log.warning("%s 查询 iCloud 存储空间失败：%s", account["name"], e)
    if count is not None or usage is not None:
        with db.connect() as conn:
            if count is not None:
                conn.execute(
                    "UPDATE accounts SET icloud_total = ?, icloud_videos = ?, counted_at = ? WHERE id = ?",
                    (count.total, count.videos, now, account_id),
                )
            if usage is not None:
                conn.execute(
                    "UPDATE accounts SET storage_total = ?, storage_used = ?, storage_photos = ?, storage_at = ? "
                    "WHERE id = ?",
                    (usage.total, usage.used, usage.photos, now, account_id),
                )
    # 增量同步事先不知道要检查多少张，没有分母
    total = count.total if count is not None and cutoff is None else None
    if total is not None:
        progress(f"已检查 0 / {total} 张", 0, total, note=f"iCloud 共 {count.total} 张，其中视频 {count.videos} 个")
    if cutoff is not None:
        since = cutoff.astimezone(tz).date().isoformat()
        progress("已检查 0 张", note=f"增量同步，检查 {since} 以后拍摄的照片")
    # 每次开关连接都要刷盘，逐张开关在 NAS 的机械盘上很慢，所以一批照片共用一个连接和事务。
    # 先取出一批再打开连接，列举照片的网络请求不占着写锁
    assets = iter(source.iter_assets())
    if cutoff is not None:
        assets = _until(assets, cutoff)
    while True:
        batch, list_error = _take(assets, BATCH_SIZE)
        with db.connect() as conn:
            for asset in batch:
                result.listed += 1
                seen.add(asset.asset_id)
                month = month_key(asset.taken_at, tz)
                if _upsert_asset(conn, account_id, asset, month, now):
                    result.new_assets += 1
                try:
                    files, size = backup_asset(conn, account_id, account_dir, source, asset, month)
                except (SourceError, OSError, sqlite3.Error) as e:
                    result.add_error(f"{asset.filename}：{e}", asset.taken_at)
                    continue
                result.downloaded += files
                result.downloaded_bytes += size
                if result.listed % 50 == 0:
                    of_total = f" / {total}" if total else ""
                    # 检查是进度条的主体；只有 NAS 上缺少或有变化的文件才下载，单独说明
                    note = f"新下载 {result.downloaded} 个文件，其余已在 NAS 上"
                    progress(f"已检查 {result.listed}{of_total} 张", result.listed, total, note=note)
        if list_error is not None:
            raise list_error
        if len(batch) < BATCH_SIZE:
            break

    seen.update(getattr(source, "unreadable", ()))
    with db.connect() as conn:
        # 只有完整列完照片库之后，才能判断哪些照片已经不在 iCloud 里
        if result.full:
            rows = conn.execute(
                "SELECT asset_id FROM assets WHERE account_id = ? AND state = 'in_icloud'", (account_id,)
            ).fetchall()
            gone = [(account_id, r["asset_id"]) for r in rows if r["asset_id"] not in seen]
            conn.executemany("UPDATE assets SET state = 'gone' WHERE account_id = ? AND asset_id = ?", gone)
            result.gone = len(gone)
            conn.execute("UPDATE accounts SET full_sync_at = ? WHERE id = ?", (now, account_id))
        since = incremental_from(datetime.fromisoformat(now), result)
        conn.execute(
            "UPDATE accounts SET incremental_from = ? WHERE id = ?",
            (since.isoformat(timespec="seconds"), account_id),
        )
        error = None
        if result.failed:
            more = "等" if result.failed > 3 else ""
            error = f"{result.failed} 张照片没有备份成功，下次同步会自动重试：{'；'.join(result.errors[:3])}{more}"
        conn.execute(
            "UPDATE accounts SET last_sync_at = ?, last_sync_error = ?, auth_state = 'ok' WHERE id = ?",
            (utcnow(), error, account_id),
        )
    return result
