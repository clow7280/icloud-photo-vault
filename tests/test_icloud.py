import base64
import json

import pytest
from pyicloud_ipd.services.photos import PhotoAsset

from icloud_photo_vault import icloud
from icloud_photo_vault.icloud import ICloudBackend, ICloudSource, to_remote_asset
from icloud_photo_vault.source import LoginRequired, SourceError


def res(size, url, checksum):
    return {"value": {"size": size, "downloadURL": url, "fileChecksum": checksum}}


def make_photo(item_type="public.heic", extra_master=None, extra_asset=None, asset_date=1683873015000):
    master = {
        "recordName": "MASTER1",
        "fields": {
            "filenameEnc": {"value": base64.b64encode("IMG_0001.HEIC".encode()).decode(), "type": "ENCRYPTED_BYTES"},
            "itemType": {"value": item_type},
            "resOriginalRes": res(1000, "https://example/orig", "c-orig"),
            "resOriginalFileType": {"value": item_type},
            "resOriginalWidth": {"value": 10},
            "resOriginalHeight": {"value": 10},
            **(extra_master or {}),
        },
    }
    asset = {
        "recordName": "ASSET1",
        "recordChangeTag": "tag7",
        "fields": {**({"assetDate": {"value": asset_date}} if asset_date else {}), **(extra_asset or {})},
    }
    return PhotoAsset(master, asset)


def test_converts_original_live_and_edit():
    photo = make_photo(
        extra_master={
            "resOriginalVidComplRes": res(500, "https://example/live", "c-live"),
            "resOriginalVidComplFileType": {"value": "com.apple.quicktime-movie"},
        },
        extra_asset={
            "resJPEGFullRes": res(800, "https://example/edit", "c-edit"),
            "resJPEGFullFileType": {"value": "public.jpeg"},
            "isFavorite": {"value": 1},
        },
    )

    asset = to_remote_asset(photo)

    assert (asset.asset_id, asset.record_name, asset.change_tag) == ("MASTER1", "ASSET1", "tag7")
    assert asset.filename == "IMG_0001.HEIC"
    assert asset.item_type == "image"
    assert asset.taken_at.isoformat() == "2023-05-12T06:30:15+00:00"
    assert {role: (v.size, v.ext) for role, v in asset.versions.items()} == {
        "original": (1000, "HEIC"),
        "live": (500, "MOV"),
        "adjusted": (800, "JPG"),
    }
    assert b"xmp:Rating" in asset.xmp or b"Rating" in asset.xmp


def test_unedited_photo_has_no_adjusted_copy():
    photo = make_photo(
        extra_asset={"resJPEGFullRes": res(1000, "https://example/orig", "c-orig"), "resJPEGFullFileType": {"value": "public.heic"}}
    )
    assert set(to_remote_asset(photo).versions) == {"original"}


def test_video_has_only_original():
    photo = make_photo(item_type="com.apple.quicktime-movie")
    asset = to_remote_asset(photo)
    assert asset.item_type == "movie" and set(asset.versions) == {"original"}


def test_missing_date_is_none():
    assert to_remote_asset(make_photo(asset_date=None)).taken_at is None


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


class FakeSession:
    def __init__(self, data):
        self.data = data
        self.posts = []

    def post(self, url, data, headers):
        self.posts.append((url, json.loads(data)))
        return FakeResponse(self.data)


class FakeLibrary:
    service_endpoint = "https://ck/database/1/com.apple.photos.cloud/production/private"
    params = {"dsid": "1"}
    zone_id = {"zoneName": "PrimarySync"}

    def __init__(self, session):
        self.session = session


def make_source(response):
    source = ICloudSource.__new__(ICloudSource)
    source.library = FakeLibrary(FakeSession(response))
    return source


def test_delete_marks_record_deleted():
    source = make_source({"records": [{"recordName": "ASSET1", "fields": {"isDeleted": {"value": 1}}}]})

    source.delete("ASSET1", "tag7")

    url, body = source.library.session.posts[0]
    assert url.startswith(FakeLibrary.service_endpoint + "/records/modify?")
    assert body["zoneID"] == {"zoneName": "PrimarySync"}
    record = body["operations"][0]["record"]
    assert record == {
        "fields": {"isDeleted": {"value": 1}},
        "recordName": "ASSET1",
        "recordType": "CPLAsset",
        "recordChangeTag": "tag7",
    }


def test_delete_reports_server_error():
    source = make_source({"records": [{"recordName": "ASSET1", "serverErrorCode": "CONFLICT", "reason": "oplock"}]})
    with pytest.raises(SourceError, match="CONFLICT"):
        source.delete("ASSET1", "old-tag")


class Sized:
    def __init__(self, n):
        self.n = n

    def __len__(self):
        return self.n


def test_count_uses_index_lookup():
    source = ICloudSource.__new__(ICloudSource)
    source.library = type("Lib", (), {"all": Sized(3200), "albums": {"Videos": Sized(250)}})()
    count = source.count()
    assert (count.total, count.videos) == (3200, 250)


def test_count_failure_is_source_error():
    source = ICloudSource.__new__(ICloudSource)
    source.library = type("Lib", (), {"all": Sized(10), "albums": {}})()
    with pytest.raises(SourceError, match="查询照片数量失败"):
        source.count()


class Response:
    def __init__(self, status, body):
        self.status_code = status
        self.ok = status < 400
        self.body = body

    def iter_content(self, chunk_size):
        for i in range(0, len(self.body), 3):
            yield self.body[i : i + 3]


class DownloadSession:
    """依次返回 results 中的结果；records/lookup 返回 lookup。"""

    def __init__(self, *results, lookup=None):
        self.results = list(results)
        self.lookup = lookup
        self.headers = None
        self.urls = []
        self.posts = []

    def get(self, url, stream, headers=None):
        self.headers = headers
        self.urls.append(url)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def post(self, url, data, headers):
        self.posts.append((url, json.loads(data)))
        return FakeResponse(self.lookup)


def remote_photo():
    from icloud_photo_vault.source import RemoteAsset, RemoteVersion

    return RemoteAsset(
        "MASTER1", "ASSET1", None, "IMG_0001.HEIC", "image", None, {"original": RemoteVersion("u", 10, "c-orig", "HEIC")}
    )


def download_source(session):
    source = ICloudSource.__new__(ICloudSource)
    source.library = FakeLibrary(session)
    return source


def download(*results, start=0, lookup=None):
    source = download_source(DownloadSession(*results, lookup=lookup))
    return b"".join(source.download(remote_photo(), "original", start)), source.library.session.headers


def lookup_of(photo):
    return {"records": [photo._master_record, photo._asset_record]}


def gone():
    from pyicloud_ipd.exceptions import PyiCloudAPIResponseException

    return PyiCloudAPIResponseException("Gone", "410")


def test_expired_url_is_refreshed_and_download_resumes():
    session = DownloadSession(gone(), Response(206, b"6789"), lookup=lookup_of(make_photo()))
    source = download_source(session)
    asset = remote_photo()

    assert b"".join(source.download(asset, "original", 6)) == b"6789"

    assert session.urls == ["u", "https://example/orig"]
    assert session.headers == {"Range": "bytes=6-"}
    url, body = session.posts[0]
    assert url.startswith(FakeLibrary.service_endpoint + "/records/lookup?")
    assert body == {"records": [{"recordName": "MASTER1"}, {"recordName": "ASSET1"}], "zoneID": FakeLibrary.zone_id}
    # 之后再续传时直接用新链接
    assert asset.versions["original"].url == "https://example/orig"


def test_changed_photo_is_not_mixed_into_partial_download():
    changed = make_photo(extra_master={"resOriginalRes": res(1000, "https://example/new", "c-new")})
    with pytest.raises(SourceError, match="已有变化") as info:
        download(gone(), start=6, lookup=lookup_of(changed))
    assert not info.value.retryable


def test_refresh_failure_is_explained():
    with pytest.raises(SourceError, match="重新获取失败"):
        download(gone(), lookup={"records": [{"recordName": "MASTER1", "serverErrorCode": "NOT_FOUND"}]})


def test_download_resumes_with_range():
    assert download(Response(206, b"6789"), start=6) == (b"6789", {"Range": "bytes=6-"})
    # 服务器忽略 Range、返回整个文件时，跳过已有的部分
    assert download(Response(200, b"0123456789"), start=6)[0] == b"6789"
    assert download(Response(200, b"0123")) == (b"0123", None)


@pytest.mark.parametrize(
    ("error", "message", "retryable"),
    [
        ("connection", "连接 iCloud 失败", True),
        ("timeout", "下载超时", True),
        ("gone", "下载链接已过期", False),
        ("busy", "iCloud 返回 HTTP 503", True),
        ("forbidden", "iCloud 返回 HTTP 403", False),
    ],
)
def test_download_errors_are_explained(error, message, retryable):
    from pyicloud_ipd.exceptions import PyiCloudConnectionErrorException
    from requests import ReadTimeout

    results = {
        "connection": [PyiCloudConnectionErrorException("Cannot connect to Apple iCloud service")],
        # 换了新链接仍然过期
        "gone": [gone(), gone()],
        "timeout": [ReadTimeout("Read timed out.")],
        "busy": [Response(503, b"")],
        "forbidden": [Response(403, b"")],
    }[error]
    with pytest.raises(SourceError) as info:
        download(*results, lookup=lookup_of(make_photo()))
    assert (str(info.value), info.value.retryable) == (message, retryable)


class StorageService:
    SETUP_ENDPOINT = "https://setup.icloud.com.cn/setup/ws/1"
    params = {"dsid": "1"}

    def __init__(self, data):
        self.data = data
        self.gets = []
        self.session = self

    def get(self, url, params):
        self.gets.append((url, params))
        return FakeResponse(self.data)


def storage_source(data):
    source = ICloudSource.__new__(ICloudSource)
    source.service = StorageService(data)
    return source


def test_storage_reads_usage_and_photos():
    source = storage_source({
        "storageUsageInfo": {"totalStorageInBytes": 200_000_000_000, "usedStorageInBytes": 150_000_000_000},
        "storageUsageByMedia": [
            {"mediaKey": "photos", "usageInBytes": 120_000_000_000},
            {"mediaKey": "backup", "usageInBytes": 20_000_000_000},
        ],
    })

    usage = source.storage()

    assert (usage.total, usage.used, usage.photos) == (200_000_000_000, 150_000_000_000, 120_000_000_000)
    assert source.service.gets == [("https://setup.icloud.com.cn/setup/ws/1/storageUsageInfo", {"dsid": "1"})]


def test_storage_without_photos_entry_and_bad_response():
    usage = storage_source({"storageUsageInfo": {"totalStorageInBytes": 5, "usedStorageInBytes": 1}}).storage()
    assert usage.photos is None
    with pytest.raises(SourceError, match="存储空间"):
        storage_source({"error": "x"}).storage()


def test_expired_session_needs_login(tmp_path, monkeypatch):
    class ExpiredService:
        """会话过期、又没有密码时，pyicloud_ipd 不报错，账号信息留空。"""

        def __init__(self, *args, **kwargs):
            self.data = {}

        @property
        def requires_2fa(self):
            return self.data["dsInfo"]["hsaVersion"] == 2

        requires_2sa = False

    monkeypatch.setattr(icloud, "PyiCloudService", ExpiredService)
    with pytest.raises(LoginRequired, match="登录已过期"):
        ICloudBackend(tmp_path).open_source(1, "cn", "a@example.com")
