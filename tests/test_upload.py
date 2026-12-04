import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pyicloud_ipd.exceptions import (
    PyiCloudAPIResponseException,
    PyiCloudServiceNotActivatedException,
)
from requests import ConnectionError as RequestsConnectionError

from icloud_photo_vault.backup import sync_account
from icloud_photo_vault.icloud import ICloudSource
from icloud_photo_vault.source import FakeBackend, SourceError, UploadRejected
from icloud_photo_vault.upload import (
    MAX_CONSECUTIVE_FAILURES,
    candidate_dirs,
    plan_upload,
    sniff,
    upload_files,
)
from icloud_photo_vault.web.app import create_app

TZ = ZoneInfo("Asia/Shanghai")


# 各种格式的文件头
JPEG = b"\xff\xd8\xff\xe1"
PNG = b"\x89PNG\r\n\x1a\n"
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00"
MOV = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00"
MP4 = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00"
CR3 = b"\x00\x00\x00\x18ftypcrx \x00\x00\x00\x01"
HEADERS = {".jpg": JPEG, ".jpeg": JPEG, ".png": PNG, ".heic": HEIC, ".heif": HEIC, ".mov": MOV, ".mp4": MP4}


def write(path: Path, data: bytes = b"photo", mtime: int = 1_700_000_000, raw: bool = False) -> Path:
    """写一个测试文件。raw 为 False 时按扩展名补上对应格式的文件头，内容才像真的照片。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b"" if raw else HEADERS.get(path.suffix.lower(), b"")
    path.write_bytes(header + data)
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def photos(cfg) -> Path:
    """上传来源目录。备份目录放在它下面，和 NAS 上的布局一样。"""
    root = cfg.upload_root
    root.mkdir(parents=True)
    (root / "iCloud").symlink_to(cfg.backup_root.resolve(), target_is_directory=True)
    return root


def progress(*_args, **_kwargs):
    pass


# ---- 列目录和清单 ----


def test_candidate_dirs_skip_backup_hidden_and_deep_dirs(cfg, photos):
    for d in ("2024-旅行/第一天/上午", "2025-毕业照", ".Trash/x", "@eaDir/x"):
        (photos / d).mkdir(parents=True)

    assert candidate_dirs(photos, cfg.backup_root) == ["2024-旅行", "2024-旅行/第一天", "2025-毕业照"]


def test_plan_lists_supported_files_and_skips_uploaded(cfg, db, account, photos):
    write(photos / "trip/a.JPG", b"a")
    write(photos / "trip/sub/b.heic", b"b")
    write(photos / "trip/c.mov", b"c")
    write(photos / "trip/notes.txt")
    write(photos / "trip/Makefile")
    write(photos / "trip/.hidden.jpg")
    write(photos / "trip/@eaDir/thumb.jpg")

    plan = plan_upload(db, photos, cfg.backup_root, account["id"], "trip")

    assert [f.rel_path for f in plan.todo] == ["trip/a.JPG", "trip/c.mov", "trip/sub/b.heic"]
    assert plan.unsupported == {"txt": 1, "无扩展名": 1}
    assert plan.done == 0

    upload_files(db, photos, TZ, account["id"], FakeBackend(cfg.state_dir).library(1, "x"), plan.todo, progress)
    assert plan_upload(db, photos, cfg.backup_root, account["id"], "trip").done == 3

    # 文件改过之后重新上传
    write(photos / "trip/a.JPG", b"a2", mtime=1_800_000_000)
    plan = plan_upload(db, photos, cfg.backup_root, account["id"], "trip")
    assert [f.rel_path for f in plan.todo] == ["trip/a.JPG"] and plan.done == 2


@pytest.mark.parametrize(
    ("head", "kind"),
    [
        (JPEG, "JPEG"),
        (PNG, "PNG"),
        (HEIC, "HEIF"),
        (b"\x00\x00\x00\x1cftypmif1\x00\x00\x00\x00", "HEIF"),
        (MOV, "视频"),
        (MP4, "视频"),
        (b"\x00\x00\x00\x08wide\x00\x00\x00\x00mdat", "视频"),
        (CR3, "Canon CR3"),
        (b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00", "AVIF"),
        (b"II*\x00\x10\x00\x00\x00CR\x02\x00", "Canon CR2"),
        (b"II*\x00\x08\x00\x00\x00\x00\x00", "TIFF 或 RAW"),
        (b"FUJIFILMCCD-RAW 0201", "Fujifilm RAF"),
        (b"photo", "无法识别的格式"),
        (b"", "无法识别的格式"),
    ],
)
def test_sniff_reads_real_format(tmp_path, head, kind):
    assert sniff(write(tmp_path / "x.jpg", head, raw=True)) == kind


def test_plan_checks_real_format_not_just_extension(cfg, db, account, photos):
    # 佳能 CR3 原片改成 .jpg，就是 iCloud 以无法转码拒收的那种文件
    write(photos / "d/IMG_1.jpg", CR3 + b"raw", raw=True)
    write(photos / "d/IMG_2.jpg", CR3 + b"raw2", raw=True)
    write(photos / "d/clip.mov", JPEG + b"x", raw=True)
    write(photos / "d/odd.png", b"????", raw=True)
    # 照片扩展名之间互换不影响上传
    write(photos / "d/IMG_3.jpg", HEIC + b"heic", raw=True)
    write(photos / "d/IMG_4.JPG", b"jpeg")
    write(photos / "d/IMG_5.CR3", b"raw")

    plan = plan_upload(db, photos, cfg.backup_root, account["id"], "d")

    assert [f.rel_path for f in plan.todo] == ["d/IMG_3.jpg", "d/IMG_4.JPG"]
    assert plan.unsupported == {"cr3": 1}
    assert plan.mismatched == {
        "jpg（实际是 Canon CR3）": 2,
        "mov（实际是 JPEG）": 1,
        "png（实际是 无法识别的格式）": 1,
    }
    assert plan.unsupported_total == 5


def test_plan_does_not_retry_rejected_files(cfg, db, account, photos, library):
    write(photos / "d/bad.jpg", b"bad")
    write(photos / "d/good.jpg", b"good")
    library.reject_upload.add("bad.jpg")
    upload_files(
        db, photos, TZ, account["id"], library,
        plan_upload(db, photos, cfg.backup_root, account["id"], "d").todo, progress,
    )

    plan = plan_upload(db, photos, cfg.backup_root, account["id"], "d")
    assert (plan.todo, plan.done, plan.rejected_before) == ([], 1, 1)

    # 文件改过之后再试
    write(photos / "d/bad.jpg", b"fixed", mtime=1_800_000_000)
    plan = plan_upload(db, photos, cfg.backup_root, account["id"], "d")
    assert [f.rel_path for f in plan.todo] == ["d/bad.jpg"] and plan.rejected_before == 0


# ---- 上传和登记 ----


def uploads(db, account_id):
    with db.connect() as conn:
        rows = conn.execute("SELECT rel_path, result FROM uploads WHERE account_id = ? ORDER BY rel_path", (account_id,))
        return {r["rel_path"]: r["result"] for r in rows}


def test_upload_records_results(cfg, db, account, photos, library):
    write(photos / "d/new.jpg", b"new")
    write(photos / "d/again.jpg", b"new")
    write(photos / "d/bad.png", b"bad")
    write(photos / "d/flaky.jpg", b"flaky")
    library.reject_upload.add("bad.png")
    library.fail_upload.add("flaky.jpg")
    plan = plan_upload(db, photos, cfg.backup_root, account["id"], "d")

    r = upload_files(db, photos, TZ, account["id"], library, plan.todo, progress)

    # 内容相同的文件按 iCloud 中已有登记，可以重试的失败不登记
    assert (r.uploaded, r.duplicate, r.rejected, r.failed) == (1, 1, 1, 1)
    assert uploads(db, account["id"]) == {"d/again.jpg": "uploaded", "d/bad.png": "rejected", "d/new.jpg": "duplicate"}
    assert [f.rel_path for f in plan_upload(db, photos, cfg.backup_root, account["id"], "d").todo] == ["d/flaky.jpg"]


def test_upload_stops_after_consecutive_failures(cfg, db, account, photos, library):
    for i in range(MAX_CONSECUTIVE_FAILURES + 3):
        write(photos / f"d/{i}.jpg", bytes([i]))
        library.fail_upload.add(f"{i}.jpg")
    plan = plan_upload(db, photos, cfg.backup_root, account["id"], "d")

    r = upload_files(db, photos, TZ, account["id"], library, plan.todo, progress)

    assert r.failed == MAX_CONSECUTIVE_FAILURES and r.stopped_with == 3


def test_uploaded_photo_is_backed_up_by_next_sync(cfg, db, account, photos, library):
    write(photos / "d/IMG_1.jpg", b"jpeg bytes", mtime=1_700_000_000)
    plan = plan_upload(db, photos, cfg.backup_root, account["id"], "d")
    upload_files(db, photos, TZ, account["id"], library, plan.todo, progress)

    r = sync_account(db, cfg.backup_root, TZ, account, library, progress)

    assert r.new_assets == 1
    assert (cfg.backup_root / "alice/2023/11/IMG_1.jpg").read_bytes() == JPEG + b"jpeg bytes"


# ---- iCloud 上传协议 ----


class Response:
    def __init__(self, data, status=200):
        self.data, self.status_code, self.ok = data, status, status < 400

    def json(self):
        return self.data


class UploadSession:
    """按顺序回放三步上传的响应，记录请求。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.posts = []

    def post(self, url, **kwargs):
        if "data" in kwargs:
            kwargs["data"] = kwargs["data"].read()
        self.posts.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class Service:
    def __init__(self, webservices):
        self.webservices = webservices

    def _get_webservice_url(self, key):
        if key not in self.webservices:
            raise PyiCloudServiceNotActivatedException("Webservice not available", key)
        return self.webservices[key]


class Library:
    params = {"dsid": "1"}
    zone_id = {"zoneName": "PrimarySync"}

    def __init__(self, session):
        self.session = session


def upload_source(*responses, webservices=None):
    source = ICloudSource.__new__(ICloudSource)
    source.service = Service({"photosupload": "https://up.icloud.com.cn"} if webservices is None else webservices)
    source.library = Library(UploadSession(*responses))
    return source


class Reserve(Response):
    """createUploadUrl 的响应要用请求里的客户端编号做键。"""

    def __init__(self, url="https://content.icloud.com.cn/put?token=x"):
        super().__init__(None)
        self.url = url


def run_upload(source, path):
    # 把 Reserve 换成按请求编号生成的响应
    session = source.library.session
    original_post = session.post

    def post(url, **kwargs):
        if session.responses and isinstance(session.responses[0], Reserve):
            reserve = session.responses.pop(0)
            client_id = next(iter(kwargs["json"]["assets"]))
            session.responses.insert(0, Response({"uploadUrls": {client_id: reserve.url}}))
        return original_post(url, **kwargs)

    session.post = post
    return source.upload(path, TZ)


RECEIPT = {"receipt": "r1", "size": 5, "fileChecksum": "c1", "wrappingKey": "w", "referenceChecksum": "rc"}


def test_upload_runs_three_steps(tmp_path):
    path = write(tmp_path / "IMG_1.jpg", b"jpeg!", mtime=1_700_000_000, raw=True)
    source = upload_source(
        Reserve(),
        Response({"singleFile": RECEIPT}),
        Response([{"uploadJobId": "j1", "cplMaster": "M1", "cplAsset": "A1", "response": {"status": 200}}]),
    )

    result = run_upload(source, path)

    assert (result.record_name, result.duplicate) == ("A1", False)
    (reserve_url, reserve), (send_url, send), (put_url, put) = source.library.session.posts
    assert reserve_url == "https://up.icloud.com.cn/photosupload/createUploadUrl?dsid=1"
    assert reserve["json"]["zoneName"] == "PrimarySync" and list(reserve["json"]["assets"].values()) == [5]
    assert send_url == "https://content.icloud.com.cn/put?token=x" and send["data"] == b"jpeg!"
    assert put_url == "https://up.icloud.com.cn/photosupload/putAsset?dsid=1"
    file = put["json"]["files"][0]
    assert file == {
        "fileName": "IMG_1.jpg",
        "lastModDate": 1_700_000_000_000,
        "timeZoneOffset": -480,
        "singleFileUploadRequest": RECEIPT,
    }
    assert put["json"]["localTimeZoneId"] == "Asia/Shanghai"
    assert put["json"]["importGroup"] == next(iter(reserve["json"]["assets"]))


def test_upload_reports_duplicate(tmp_path):
    path = write(tmp_path / "IMG_1.jpg")
    source = upload_source(
        Reserve(),
        Response({"singleFile": RECEIPT}),
        Response([{"cplAsset": "A0", "response": {"status": 409, "errorMessage": "duplicate"}}]),
    )
    assert run_upload(source, path).duplicate is True


@pytest.mark.parametrize(
    "send, error, retryable",
    [
        (PyiCloudAPIResponseException("Unsupported Media Type", "415"), UploadRejected, False),
        (Response({"error": "too large"}, status=413), UploadRejected, False),
        (PyiCloudAPIResponseException("Authentication required", "421"), SourceError, False),
        (Response({}, status=503), SourceError, True),
        (RequestsConnectionError("reset"), SourceError, True),
    ],
)
def test_upload_errors_are_classified(tmp_path, send, error, retryable):
    path = write(tmp_path / "IMG_1.heic")
    source = upload_source(Reserve(), send)
    with pytest.raises(error) as e:
        run_upload(source, path)
    assert e.value.retryable is retryable
    if error is SourceError:
        assert not isinstance(e.value, UploadRejected)


def test_upload_rejected_at_registration(tmp_path):
    path = write(tmp_path / "IMG_1.heic")
    source = upload_source(
        Reserve(),
        Response({"singleFile": RECEIPT}),
        Response([{"response": {"status": 415, "isRetryable": False, "errorMessage": "unsupported"}}]),
    )
    with pytest.raises(UploadRejected, match="unsupported"):
        run_upload(source, path)


def test_upload_refuses_plain_http_target(tmp_path):
    path = write(tmp_path / "IMG_1.jpg")
    source = upload_source(Reserve("http://content.example/put"))
    with pytest.raises(SourceError, match="没有返回可用的地址"):
        run_upload(source, path)
    assert len(source.library.session.posts) == 1


def test_upload_needs_photosupload_service(tmp_path):
    path = write(tmp_path / "IMG_1.jpg")
    with pytest.raises(SourceError, match="没有提供照片上传接口"):
        upload_source(webservices={}).upload(path, TZ)


# ---- 网页 ----


@pytest.fixture
def client(cfg, photos):
    app = create_app(cfg, backend=FakeBackend(cfg.state_dir, count=5), start_scheduler=False)
    with TestClient(app) as client:
        client.app_state = app.state
        yield client


def login(client) -> int:
    r = client.post("/accounts", data={"name": "alice", "apple_id": "alice@example.com", "domain": "cn"})
    account_id = int(re.search(r"/accounts/(\d+)/login", r.text).group(1))
    client.post(f"/accounts/{account_id}/login", data={"password": "pw", "flow": "new"})
    client.post(f"/accounts/{account_id}/code", data={"code": "123456", "flow": "new"})
    client.app_state.jobs.wait(30)
    return account_id


def test_upload_from_account_page(client, photos):
    write(photos / "毕业照/a.jpg", b"a")
    write(photos / "毕业照/b.png", b"b")
    write(photos / "毕业照/readme.txt")
    account_id = login(client)

    page = client.get(f"/accounts/{account_id}").text
    assert "上传到 iCloud" in page and '<option value="毕业照">' in page and 'value="iCloud"' not in page

    review = client.get(f"/accounts/{account_id}/upload", params={"dir": "毕业照"}).text
    assert "确认上传到 iCloud" in review and "毕业照/a.jpg" in review and "txt 1" in review
    assert 'name="expected" value="2"' in review

    r = client.post(f"/accounts/{account_id}/upload", data={"dir": "毕业照", "expected": "2"})
    assert "请勾选确认框" in r.text

    r = client.post(f"/accounts/{account_id}/upload", data={"dir": "毕业照", "expected": "2", "confirm": "yes"})
    assert "已开始上传 2 个文件" in r.text
    jobs = client.app_state.jobs
    assert jobs.wait(30)
    task = jobs.history[0]
    assert task.name == "上传到 alice" and task.ok
    assert task.summary.startswith("毕业照 上传到 alice：新上传 2 个，iCloud 中已有 0 个")
    events = client.get("/log?view=events").text
    assert "上传照片" in events and "alice：上传 毕业照 中的 2 个文件" in events

    review = client.get(f"/accounts/{account_id}/upload", params={"dir": "毕业照"}).text
    assert "没有要上传的文件" in review


def test_upload_rejects_unlisted_dir_and_changed_plan(client, photos):
    write(photos / "d/a.jpg")
    account_id = login(client)

    for bad in ("iCloud", "..", "../data", "missing"):
        assert client.get(f"/accounts/{account_id}/upload", params={"dir": bad}).status_code == 400, bad

    r = client.post(f"/accounts/{account_id}/upload", data={"dir": "d", "expected": "5", "confirm": "yes"})
    assert "目录中的文件已经变化" in r.text


def test_upload_task_with_rejections_is_not_plain_done(client, photos):
    write(photos / "d/ok.jpg", b"ok")
    write(photos / "d/bad.jpg", b"bad")
    write(photos / "d/raw.jpg", CR3 + b"raw", raw=True)
    account_id = login(client)
    jobs = client.app_state.jobs
    library = jobs.backend.library(account_id, "alice@example.com")
    library.reject_upload.update({"bad.jpg", "bad2.jpg"})

    # 扩展名被改过的 RAW 在核对清单时就列出来，不发给 iCloud
    review = client.get(f"/accounts/{account_id}/upload", params={"dir": "d"}).text
    assert "jpg（实际是 Canon CR3） 1" in review and "需要先转成 JPEG 或 HEIC" in review
    assert 'name="expected" value="2"' in review

    client.post(f"/accounts/{account_id}/upload", data={"dir": "d", "expected": "2", "confirm": "yes"})
    assert jobs.wait(30)
    task = jobs.history[0]
    assert task.state == "warning" and task.ok
    assert "被拒收 1 个" in task.summary and "格式不支持跳过 1 个（jpg（实际是 Canon CR3） 1 个）" in task.summary
    assert "上传到 alice有问题" in client.get("/statusbar").text
    assert "有问题" in client.get("/log?view=tasks").text

    # 之前被拒收的文件不再上传；这次要上传的全部被拒收时算失败
    write(photos / "d/bad2.jpg", b"bad2")
    review = client.get(f"/accounts/{account_id}/upload", params={"dir": "d"}).text
    assert "之前被 iCloud 拒收" in review and 'name="expected" value="1"' in review
    client.post(f"/accounts/{account_id}/upload", data={"dir": "d", "expected": "1", "confirm": "yes"})
    assert jobs.wait(30)
    assert jobs.history[0].state == "failed"
    assert "上传到 alice失败" in client.get("/statusbar").text
