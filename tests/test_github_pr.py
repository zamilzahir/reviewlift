"""Tests for the GitHub PR link feature. No real network calls are made."""

import pytest
import requests
from fastapi.testclient import TestClient

from reviewlift import api
from reviewlift.tools import github_pr
from reviewlift.tools.github_pr import (
    PRFetchError,
    fetch_pr_diff,
    fit_to_limit,
    parse_pr_url,
    split_files,
)


def file_diff(path, body_lines=3):
    body = "".join(f"+line {i}\n" for i in range(body_lines))
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{body_lines} @@\n{body}"


class FakeResponse:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self._bytes = text.encode()

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._bytes), chunk_size):
            yield self._bytes[i:i + chunk_size]

    def close(self):
        pass


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response


# ---------- URL parsing ----------

@pytest.mark.parametrize("url", [
    "https://github.com/pallets/click/pull/2800",
    "https://github.com/pallets/click/pull/2800/",
    "https://github.com/pallets/click/pull/2800/files",
    "https://github.com/pallets/click/pull/2800.diff",
    "https://github.com/pallets/click/pull/2800#issuecomment-1",
    "  https://github.com/pallets/click/pull/2800  ",
    "https://www.github.com/pallets/click/pull/2800",
])
def test_valid_urls(url):
    assert parse_pr_url(url) == ("pallets", "click", 2800)


@pytest.mark.parametrize("url", [
    "",
    "not a link",
    "http://github.com/a/b/pull/1",                 # not https
    "https://evil.com/a/b/pull/1",
    "https://github.com.evil.com/a/b/pull/1",
    "https://evil.com/https://github.com/a/b/pull/1",
    "https://github.com/a/b/issues/1",
    "https://github.com/a/b/pull/abc",
    "https://github.com/a/b/pull/1/../../x",
    "https://169.254.169.254/latest/meta-data",
    "https://localhost:8000/pull/1",
    "https://github.com/a/b/pull/12345678",         # number too long
])
def test_rejected_urls(url):
    with pytest.raises(PRFetchError) as e:
        parse_pr_url(url)
    assert e.value.status == 400


# ---------- file splitting and trimming ----------

def test_split_files():
    diff = file_diff("a.py") + file_diff("dir/b.py")
    assert [p for p, _ in split_files(diff)] == ["a.py", "dir/b.py"]


def test_everything_fits_unchanged():
    diff = file_diff("a.py") + file_diff("b.py")
    out, total, skipped, trimmed = fit_to_limit(diff, 10_000)
    assert out == diff and total == 2 and skipped == [] and trimmed is None


def test_whole_files_only_and_skipped_are_reported():
    small, big = file_diff("small.py"), file_diff("big.py", 400)
    out, total, skipped, trimmed = fit_to_limit(small + big, 500)
    assert "small.py" in out and "big.py" not in out
    assert skipped == ["big.py"] and total == 2 and trimmed is None


def test_lockfiles_and_images_are_skipped():
    diff = file_diff("app.py") + file_diff("package-lock.json", 50) + file_diff("logo.png")
    out, total, skipped, _ = fit_to_limit(diff, 10_000)
    assert "app.py" in out and "package-lock" not in out and "logo.png" not in out
    assert set(skipped) == {"package-lock.json", "logo.png"}


def test_single_oversized_file_is_cut_at_a_line():
    out, _, skipped, trimmed = fit_to_limit(file_diff("huge.py", 1000), 300)
    assert trimmed == "huge.py" and skipped == []
    assert len(out) <= 301 and out.endswith("\n")


# ---------- fetching ----------

def test_fetch_builds_api_url_itself_and_never_requests_user_text():
    session = FakeSession(FakeResponse(200, file_diff("a.py")))
    pr = fetch_pr_diff("https://github.com/pallets/click/pull/2800.diff", 6000, session)
    url, kwargs = session.calls[0]
    assert url == "https://api.github.com/repos/pallets/click/pulls/2800"
    assert kwargs["timeout"] == github_pr.FETCH_TIMEOUT_SECONDS
    assert pr.label == "pallets/click#2800" and pr.files_included == 1 and not pr.truncated


def test_fetch_sends_token_only_when_set(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "abc")
    s = FakeSession(FakeResponse(200, file_diff("a.py")))
    fetch_pr_diff("https://github.com/a/b/pull/1", 6000, s)
    assert s.calls[0][1]["headers"]["Authorization"] == "Bearer abc"
    monkeypatch.delenv("GITHUB_TOKEN")
    s = FakeSession(FakeResponse(200, file_diff("a.py")))
    fetch_pr_diff("https://github.com/a/b/pull/1", 6000, s)
    assert "Authorization" not in s.calls[0][1]["headers"]


@pytest.mark.parametrize("status,expected", [(404, 404), (403, 503), (429, 503), (406, 422), (500, 502)])
def test_github_errors_become_friendly_errors(status, expected):
    with pytest.raises(PRFetchError) as e:
        fetch_pr_diff("https://github.com/a/b/pull/1", 6000, FakeSession(FakeResponse(status)))
    assert e.value.status == expected


def test_timeout_and_network_errors():
    with pytest.raises(PRFetchError) as e:
        fetch_pr_diff("https://github.com/a/b/pull/1", 6000, FakeSession(error=requests.Timeout()))
    assert e.value.status == 504
    with pytest.raises(PRFetchError) as e:
        fetch_pr_diff("https://github.com/a/b/pull/1", 6000, FakeSession(error=requests.ConnectionError()))
    assert e.value.status == 502


def test_download_cap(monkeypatch):
    monkeypatch.setattr(github_pr, "MAX_DOWNLOAD_BYTES", 1000)
    with pytest.raises(PRFetchError) as e:
        fetch_pr_diff("https://github.com/a/b/pull/1", 6000, FakeSession(FakeResponse(200, "x" * 5000)))
    assert e.value.status == 413


def test_empty_and_generated_only_prs():
    with pytest.raises(PRFetchError):
        fetch_pr_diff("https://github.com/a/b/pull/1", 6000, FakeSession(FakeResponse(200, "  \n")))
    with pytest.raises(PRFetchError) as e:
        fetch_pr_diff("https://github.com/a/b/pull/1", 6000,
                      FakeSession(FakeResponse(200, file_diff("yarn.lock", 5))))
    assert "lockfile" in str(e.value)


# ---------- the HTTP endpoint ----------

@pytest.fixture
def client(monkeypatch):
    api._hits.clear()
    api._day.update(date="", count=0)
    monkeypatch.setattr(api, "RATE_LIMIT_PER_MIN", 4)
    monkeypatch.setattr(api, "DAILY_REVIEW_CAP", 60)
    return TestClient(api.app)


class FakeFinding:
    pass


def stub_review(monkeypatch, captured):
    def fake_run(label, diff):
        captured.append((label, diff))
        return {"label": label, "findings": [], "confidence": 0.9, "cost_report": {}, "trace_summary": {}}
    monkeypatch.setattr(api, "_run_review", fake_run)


def test_endpoint_rejects_bad_link_without_using_a_rate_slot(client):
    for _ in range(10):
        assert client.post("/api/review-pr", json={"url": "https://evil.com/x"}).status_code == 400
    assert api._day["count"] == 0


def test_endpoint_happy_path_returns_pr_info(client, monkeypatch):
    captured = []
    stub_review(monkeypatch, captured)
    monkeypatch.setattr(api, "fetch_pr_diff", lambda url, n: github_pr.PRDiff(
        diff=file_diff("a.py"), owner="a", repo="b", number=7,
        files_total=3, files_included=1, skipped=["x.py", "y.py"]))
    r = client.post("/api/review-pr", json={"url": "https://github.com/a/b/pull/7"})
    assert r.status_code == 200
    body = r.json()
    assert body["pr"]["label"] == "a/b#7" and body["pr"]["truncated"] is True
    assert body["pr"]["files_total"] == 3 and body["pr"]["skipped"] == ["x.py", "y.py"]
    assert captured[0][0] == "a/b#7"


def test_endpoint_maps_fetch_errors(client, monkeypatch):
    def boom(url, n):
        raise PRFetchError("Pull request not found.", 404)
    monkeypatch.setattr(api, "fetch_pr_diff", boom)
    r = client.post("/api/review-pr", json={"url": "https://github.com/a/b/pull/7"})
    assert r.status_code == 404 and "not found" in r.json()["detail"]


def test_endpoint_is_rate_limited(client, monkeypatch):
    stub_review(monkeypatch, [])
    monkeypatch.setattr(api, "fetch_pr_diff", lambda url, n: github_pr.PRDiff(
        diff=file_diff("a.py"), owner="a", repo="b", number=1, files_total=1, files_included=1))
    codes = [client.post("/api/review-pr", json={"url": "https://github.com/a/b/pull/1"}).status_code
             for _ in range(6)]
    assert codes[:4] == [200] * 4 and codes[4:] == [429, 429]


def test_failed_fetch_still_counts_toward_rate_limit(client, monkeypatch):
    def boom(url, n):
        raise PRFetchError("nope", 404)
    monkeypatch.setattr(api, "fetch_pr_diff", boom)
    codes = [client.post("/api/review-pr", json={"url": "https://github.com/a/b/pull/1"}).status_code
             for _ in range(6)]
    assert codes == [404] * 4 + [429] * 2
