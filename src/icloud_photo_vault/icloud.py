"""通过 icloudpd 自带的 pyicloud_ipd 访问 iCloud 照片。"""

import json
import logging
import threading
import urllib.parse
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from icloudpd.xmp_sidecar import build_metadata, generate_xml
from pyicloud_ipd.asset_version import ITEM_TYPE_EXTENSIONS
from pyicloud_ipd.base import PyiCloudService
from pyicloud_ipd.exceptions import (
    PyiCloudAPIResponseException,
    PyiCloudConnectionErrorException,
    PyiCloudException,
    PyiCloudServiceUnavailableException,
)
from pyicloud_ipd.item_type import AssetItemType
from pyicloud_ipd.services.photos import PhotoAsset, PhotoLibrary
from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize
from requests import RequestException, Timeout

from .source import (
    LibraryCount,
    LoginRequired,
    PhotoSource,
    RemoteAsset,
    RemoteVersion,
    SourceError,
    StorageUsage,
    Uploaded,
    UploadRejected,
)

log = logging.getLogger(__name__)

CHUNK_SIZE = 1 << 20
# 这些 HTTP 状态表示服务器暂时忙，稍后重试可能成功
RETRY_STATUS = {429, 500, 502, 503, 504}
# 上传时的这些 HTTP 状态和文件本身无关：登录失效、没有权限或请求超时
UPLOAD_SESSION_STATUS = {401, 403, 408, 421, 450}
# putAsset 用 409 表示 iCloud 中已有相同的照片
UPLOAD_READ_TIMEOUT = 300
DUPLICATE_STATUS = 409


def download_error(e: Exception) -> SourceError:
    """把下载时的异常转成说明清楚、标明能否重试的 SourceError。"""
    if isinstance(e, PyiCloudConnectionErrorException):
        return SourceError("连接 iCloud 失败", retryable=True)
    if isinstance(e, PyiCloudServiceUnavailableException):
        return SourceError("iCloud 暂时不可用", retryable=True)
    if isinstance(e, Timeout):
        return SourceError("下载超时", retryable=True)
    if isinstance(e, RequestException):
        return SourceError(f"网络中断：{type(e).__name__}", retryable=True)
    if isinstance(e, PyiCloudAPIResponseException) and e.code == "410":
        # 下载链接是列出照片时拿到的，有时效；重试同一个链接没有用，下次同步会拿到新链接
        return SourceError("下载链接已过期")
    if isinstance(e, PyiCloudAPIResponseException) and e.code and e.code.isdigit():
        return SourceError(f"iCloud 返回 HTTP {e.code}", retryable=int(e.code) in RETRY_STATUS)
    return SourceError(f"iCloud 返回错误：{e}")


def upload_error(step: str, e: Exception | None = None, status: int | None = None) -> SourceError:
    """把上传时的错误转成 SourceError。和文件本身有关的 4xx 是拒收，重传也不会成功。"""
    if isinstance(e, PyiCloudConnectionErrorException | PyiCloudServiceUnavailableException | RequestException):
        return SourceError(f"{step}失败：网络中断或 iCloud 暂时不可用", retryable=True)
    if isinstance(e, PyiCloudAPIResponseException) and e.code and e.code.isdigit():
        status = int(e.code)
    if status is None:
        return SourceError(f"{step}失败：{e}")
    if 400 <= status < 500 and status not in UPLOAD_SESSION_STATUS | RETRY_STATUS:
        return UploadRejected(f"{step}被 iCloud 拒收：HTTP {status}")
    if status in UPLOAD_SESSION_STATUS:
        return SourceError(f"{step}失败：HTTP {status}，可能需要重新登录")
    return SourceError(f"{step}失败：HTTP {status}", retryable=status in RETRY_STATUS)


def _ext(file_type: str, fallback_name: str) -> str:
    if file_type in ITEM_TYPE_EXTENSIONS:
        return ITEM_TYPE_EXTENSIONS[file_type]
    suffix = Path(fallback_name).suffix.lstrip(".")
    return suffix.upper() or "BIN"


def _xmp(photo: PhotoAsset) -> bytes | None:
    try:
        doc = generate_xml(build_metadata(photo._asset_record))
        return ElementTree.tostring(doc, encoding="utf-8", xml_declaration=True)
    except Exception as e:  # XMP 只是附加信息，生成失败不影响备份
        log.warning("无法生成 %s 的 XMP：%s", photo.filename, e)
        return None


def _taken_at(photo: PhotoAsset):
    # 没有拍摄日期时 pyicloud_ipd 会退回 1970 年，这里如实返回 None
    try:
        photo._asset_record["fields"]["assetDate"]["value"]
    except (KeyError, TypeError):
        return None
    return photo.asset_date


def to_remote_asset(photo: PhotoAsset) -> RemoteAsset:
    versions = photo.versions
    original = versions.get(AssetVersionSize.ORIGINAL)
    if original is None:
        raise SourceError(f"{photo.filename} 没有原图版本")
    filename = photo.filename
    remote: dict[str, RemoteVersion] = {
        "original": RemoteVersion(original.url, original.size, original.checksum, _ext(original.type, filename))
    }
    is_image = photo.item_type != AssetItemType.MOVIE
    if is_image:
        lookups = (
            ("alternative", AssetVersionSize.ALTERNATIVE),
            ("adjusted", AssetVersionSize.ADJUSTED),
            ("live", LivePhotoVersionSize.ORIGINAL),
        )
        for role, key in lookups:
            version = versions.get(key)
            # 没有编辑过的照片，编辑版与原图是同一个文件，不重复下载
            if version is not None and version.checksum != original.checksum:
                remote[role] = RemoteVersion(version.url, version.size, version.checksum, _ext(version.type, filename))
    return RemoteAsset(
        asset_id=photo.id,
        record_name=photo._asset_record["recordName"],
        change_tag=photo._asset_record.get("recordChangeTag"),
        filename=filename,
        item_type="image" if is_image else "movie",
        taken_at=_taken_at(photo),
        versions=remote,
        xmp=_xmp(photo),
    )


class ICloudSource:
    def __init__(self, service: PyiCloudService):
        self.service = service
        self.library: PhotoLibrary = service.photos
        # 无法解析的照片记在这里，同步时不会把它们误判为已从 iCloud 删除
        self.unreadable: list[str] = []

    def iter_assets(self) -> Iterator[RemoteAsset]:
        self.unreadable = []
        for photo in self.library.all:
            try:
                yield to_remote_asset(photo)
            except (SourceError, KeyError, ValueError) as e:
                log.warning("跳过无法解析的照片 %s：%s", photo.id, e)
                self.unreadable.append(photo.id)

    def count(self) -> LibraryCount:
        """用 iCloud 的计数索引查询数量，一次请求就能得到，不用逐张列出照片。"""
        try:
            total = len(self.library.all)
            videos = len(self.library.albums["Videos"])
        except (PyiCloudException, RequestException, KeyError, ValueError) as e:
            raise SourceError(f"查询照片数量失败：{e}") from e
        return LibraryCount(total, videos)

    def storage(self) -> StorageUsage:
        """查询账号的 iCloud 存储空间，与 iCloud 网页版的“账户设置”用的是同一个接口。"""
        url = f"{self.service.SETUP_ENDPOINT}/storageUsageInfo"
        try:
            data = self.service.session.get(url, params=self.service.params).json()
            info = data["storageUsageInfo"]
            media = {m.get("mediaKey"): m.get("usageInBytes") for m in data.get("storageUsageByMedia") or []}
            photos = media.get("photos")
            return StorageUsage(
                int(info["totalStorageInBytes"]),
                int(info["usedStorageInBytes"]),
                int(photos) if photos is not None else None,
            )
        except (PyiCloudException, RequestException, KeyError, TypeError, ValueError) as e:
            raise SourceError(f"查询 iCloud 存储空间失败：{e}") from e

    def _refresh_url(self, asset: RemoteAsset, role: str) -> None:
        """重新查询这张照片，换上新的下载链接。"""
        body = {
            "records": [{"recordName": asset.asset_id}, {"recordName": asset.record_name}],
            "zoneID": self.library.zone_id,
        }
        url = f"{self.library.service_endpoint}/records/lookup?{urllib.parse.urlencode(self.library.params)}"
        try:
            response = self.library.session.post(
                url, data=json.dumps(body), headers={"Content-type": "application/json"}
            )
            records = {r.get("recordName"): r for r in response.json().get("records") or []}
            master, record = records[asset.asset_id], records[asset.record_name]
            if "fields" not in master or "fields" not in record:
                raise KeyError(master.get("serverErrorCode") or record.get("serverErrorCode"))
            fresh = to_remote_asset(PhotoAsset(master, record)).versions.get(role)
        except (PyiCloudException, RequestException, SourceError, KeyError, ValueError) as e:
            raise SourceError(f"下载链接已过期，重新获取失败：{e}") from e
        old = asset.versions[role]
        if fresh is None or fresh.checksum != old.checksum:
            raise SourceError("照片在 iCloud 中已有变化，下次同步再下载")
        asset.versions[role] = fresh

    def download(self, asset: RemoteAsset, role: str, start: int = 0) -> Iterator[bytes]:
        headers = {"Range": f"bytes={start}-"} if start else None
        # 下载链接是列照片时按页拿到的，约 15 分钟后失效（HTTP 410）。
        # 一页 100 张里大视频多时，排在后面的会等到链接过期，这时重新查询一次再下载
        for refreshed in (False, True):
            try:
                response = self.library.session.get(asset.versions[role].url, stream=True, headers=headers)
                break
            except PyiCloudAPIResponseException as e:
                if e.code != "410" or refreshed:
                    raise download_error(e) from e
                log.info("%s 的下载链接已过期，重新获取", asset.filename)
                self._refresh_url(asset, role)
            except (PyiCloudException, RequestException) as e:
                raise download_error(e) from e
        if not response.ok:
            status = response.status_code
            raise SourceError(f"iCloud 返回 HTTP {status}", retryable=status in RETRY_STATUS)
        # 服务器没有按 Range 只返回后半段时，自己跳过已经下载的部分
        skip = start if start and response.status_code != 206 else 0
        try:
            for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                if skip:
                    dropped = min(skip, len(chunk))
                    chunk, skip = chunk[dropped:], skip - dropped
                    if not chunk:
                        continue
                yield chunk
        except RequestException as e:
            raise download_error(e) from e

    def delete(self, record_name: str, change_tag: str | None) -> None:
        """与 icloudpd 的 Move 模式相同：把记录标记为已删除，照片进入“最近删除”。"""
        record: dict[str, Any] = {
            "fields": {"isDeleted": {"value": 1}},
            "recordName": record_name,
            "recordType": "CPLAsset",
        }
        if change_tag:
            record["recordChangeTag"] = change_tag
        body = {
            "atomic": True,
            "desiredKeys": ["isDeleted"],
            "operations": [{"operationType": "update", "record": record}],
            "zoneID": self.library.zone_id,
        }
        url = f"{self.library.service_endpoint}/records/modify?{urllib.parse.urlencode(self.library.params)}"
        try:
            response = self.library.session.post(
                url, data=json.dumps(body), headers={"Content-type": "application/json"}
            )
            data = response.json()
        except (PyiCloudException, RequestException, ValueError) as e:
            raise SourceError(f"删除 {record_name} 失败：{e}") from e
        records = data.get("records") or []
        if not records:
            raise SourceError(f"删除 {record_name} 失败：iCloud 没有返回记录")
        error = records[0].get("serverErrorCode")
        if error:
            raise SourceError(f"删除 {record_name} 失败：{error} {records[0].get('reason', '')}".strip())


    # ---- 上传 ----
    # pyicloud_ipd 没有上传功能。下面参照 pyicloud（MIT 许可证）的 photos/upload.py 移植
    # Apple 在 2026-08 启用的三步上传：申请上传地址、发送文件内容、登记为照片

    def _upload_post(self, url: str, step: str, **kwargs) -> Any:
        try:
            response = self.library.session.post(url, **kwargs)
        except (PyiCloudException, RequestException) as e:
            raise upload_error(step, e) from e
        # 返回 JSON 的错误响应，pyicloud_ipd 不一定会抛异常
        if not response.ok:
            raise upload_error(step, status=response.status_code)
        try:
            return response.json()
        except ValueError as e:
            raise SourceError(f"{step}失败：iCloud 返回的不是 JSON") from e

    def upload(self, path: Path, timezone: ZoneInfo) -> Uploaded:
        try:
            base = self.service._get_webservice_url("photosupload")
        except PyiCloudException as e:
            raise SourceError("这个账号的 iCloud 没有提供照片上传接口") from e
        params = urllib.parse.urlencode(self.library.params)
        zone = self.library.zone_id["zoneName"]
        client_id = str(uuid.uuid4())
        st = path.stat()

        data = self._upload_post(
            f"{base}/photosupload/createUploadUrl?{params}", "申请上传地址",
            json={"zoneName": zone, "assets": {client_id: st.st_size}},
        )
        target = (data.get("uploadUrls") or {}).get(client_id) if isinstance(data, dict) else None
        # 上传地址里带着访问令牌，不是 HTTPS 时不发送
        if not target or urllib.parse.urlparse(target).scheme != "https":
            raise SourceError("申请上传地址失败：iCloud 没有返回可用的地址")

        # 大视频发送完以后 iCloud 要一段时间才响应，读取超时比默认的 30 秒放宽
        with path.open("rb") as fh:
            data = self._upload_post(target, "发送文件", data=fh, timeout=(30, UPLOAD_READ_TIMEOUT))
        receipt = data.get("singleFile") if isinstance(data, dict) else None
        if not isinstance(receipt, dict):
            raise SourceError("发送文件失败：iCloud 没有返回上传凭据")

        # timeZoneOffset 沿用网页版 JavaScript 的约定：UTC 减去本地时间的分钟数
        offset = datetime.fromtimestamp(st.st_mtime, timezone).utcoffset()
        minutes = -int(offset.total_seconds() // 60) if offset else 0
        results = self._upload_post(
            f"{base}/photosupload/putAsset?{params}", "登记照片",
            json={
                "zoneName": zone,
                "files": [{
                    "fileName": path.name,
                    "lastModDate": int(st.st_mtime * 1000),
                    "timeZoneOffset": minutes,
                    "singleFileUploadRequest": receipt,
                }],
                "localTimeZoneId": timezone.key,
                "importGroup": client_id,
            },
        )
        if not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict):
            raise SourceError("登记照片失败：iCloud 返回的结果无法识别")
        result = results[0]
        status_block = result.get("response") or {}
        status = status_block.get("status")
        if status == DUPLICATE_STATUS:
            return Uploaded(result.get("cplAsset"), duplicate=True)
        if isinstance(status, int) and status >= 400:
            reason = status_block.get("errorMessage") or f"HTTP {status}"
            if status_block.get("isRetryable"):
                raise SourceError(f"登记照片失败：{reason}", retryable=True)
            raise UploadRejected(f"登记照片被 iCloud 拒收：{reason}")
        return Uploaded(result.get("cplAsset"), duplicate=False)


class ICloudBackend:
    def __init__(self, sessions_dir: Path):
        self.sessions_dir = sessions_dir
        self._pending: dict[int, PyiCloudService] = {}
        self._lock = threading.Lock()

    def _cookie_dir(self, account_id: int) -> str:
        return str(self.sessions_dir / str(account_id))

    def start_login(self, account_id: int, domain: str, apple_id: str, password: str) -> str:
        if not password:
            raise SourceError("密码不能为空")
        try:
            service = PyiCloudService(
                domain, apple_id, lambda: password, cookie_directory=self._cookie_dir(account_id)
            )
        except PyiCloudException as e:
            raise SourceError(f"登录失败：{e}") from e
        if service.requires_2sa and not service.requires_2fa:
            raise SourceError("这个账号使用旧版两步验证，暂不支持")
        if service.requires_2fa:
            if not service.trigger_push_notification():
                log.info("没能主动推送验证码，用户仍可以输入从其他途径收到的验证码")
            with self._lock:
                self._pending[account_id] = service
            return "need_code"
        return "ok"

    def submit_code(self, account_id: int, code: str) -> bool:
        with self._lock:
            service = self._pending.get(account_id)
        if service is None:
            raise SourceError("请先输入密码")
        try:
            ok = service.validate_2fa_code(code.strip())
        except PyiCloudException as e:
            raise SourceError(f"验证失败：{e}") from e
        if ok:
            with self._lock:
                self._pending.pop(account_id, None)
        return ok

    def open_source(self, account_id: int, domain: str, apple_id: str) -> PhotoSource:
        try:
            service = PyiCloudService(
                domain, apple_id, lambda: None, cookie_directory=self._cookie_dir(account_id)
            )
        except PyiCloudException as e:
            raise LoginRequired(f"需要重新登录：{e}") from e
        # 会话过期后 pyicloud_ipd 要用密码重新登录，这里没有密码，它会不报错直接返回，账号信息是空的
        if "dsInfo" not in service.data:
            raise LoginRequired("登录已过期，需要重新登录")
        if service.requires_2fa or service.requires_2sa:
            raise LoginRequired("需要重新做双重认证")
        try:
            return ICloudSource(service)
        except PyiCloudException as e:
            raise SourceError(f"无法打开照片库：{e}") from e
