import hashlib
import shutil
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from dispute_casework import sources
from dispute_casework.sources import RECORD, SOURCES, SOURCES_DIR, Source, fetch, verify


def test_every_kept_source_matches_its_record() -> None:
    verify(SOURCES_DIR)
    assert {path.name for path in SOURCES_DIR.iterdir()} == {RECORD} | {
        source.name for source in SOURCES if source.kept
    }


def test_a_source_that_is_not_kept_has_only_its_hash_in_the_repository() -> None:
    (citizens,) = [source for source in SOURCES if not source.kept]
    assert not (SOURCES_DIR / citizens.name).exists()
    assert (SOURCES_DIR / RECORD).read_text(encoding="utf-8").count(citizens.url) == 1


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    directory = tmp_path / "sources"
    shutil.copytree(SOURCES_DIR, directory)
    return directory


def test_verify_refuses_an_altered_source(archive: Path) -> None:
    with (archive / SOURCES[0].name).open("ab") as kept:
        kept.write(b"\0")
    with pytest.raises(ValueError, match=f"{SOURCES[0].name} does not match"):
        verify(archive)


def test_verify_refuses_a_missing_source(archive: Path) -> None:
    (archive / SOURCES[0].name).unlink()
    with pytest.raises(FileNotFoundError, match=SOURCES[0].name):
        verify(archive)


def test_verify_refuses_a_file_not_in_the_record(archive: Path) -> None:
    (archive / "extra.pdf").write_bytes(b"%PDF-")
    with pytest.raises(ValueError, match="extra.pdf"):
        verify(archive)


def test_verify_refuses_a_source_present_that_is_recorded_as_not_kept(
    archive: Path,
) -> None:
    (citizens,) = [source for source in SOURCES if not source.kept]
    (archive / citizens.name).write_bytes(b"%PDF-")
    with pytest.raises(ValueError, match="recorded as not kept"):
        verify(archive)


def pdfs(content_type: str) -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=b"%PDF-" + request.url.path.encode(),
            headers={"content-type": content_type},
        )
    )


def test_fetch_keeps_what_it_may_and_records_every_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sources,
        "SOURCES",
        [
            Source("kept.pdf", "https://example.test/a.pdf"),
            Source("hash-only.pdf", "https://example.test/b.pdf", kept=False),
        ],
    )
    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=pdfs("application/pdf"))
    )
    fetch(tmp_path)
    verify(tmp_path)
    assert {path.name for path in tmp_path.iterdir()} == {"kept.pdf", RECORD}


def test_fetch_refuses_an_answer_that_is_not_a_pdf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sources, "SOURCES", [Source("a.pdf", "https://example.test/a")])
    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=pdfs("text/html"))
    )
    with pytest.raises(ValueError, match="answered 'text/html', not a PDF"):
        fetch(tmp_path / "sources")
    assert list(tmp_path.iterdir()) == []


def answering(respond: Callable[[httpx.Request], httpx.Response]) -> Any:
    return partial(httpx.Client, transport=httpx.MockTransport(respond))


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(
            200, content=b"<html>", headers={"content-type": "application/pdf"}
        ),
        httpx.Response(200, content=b"%PDF-1.7"),
    ],
    ids=["a PDF in name only", "no content type"],
)
def test_fetch_refuses_an_answer_that_is_not_a_pdf_in_its_bytes_or_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: httpx.Response
) -> None:
    monkeypatch.setattr(sources, "SOURCES", [Source("a.pdf", "https://example.test/a")])
    monkeypatch.setattr(httpx, "Client", answering(lambda request: answer))
    with pytest.raises(ValueError, match="not a PDF"):
        fetch(tmp_path / "sources")
    assert list(tmp_path.iterdir()) == []


def test_fetch_with_only_hash_only_sources_writes_the_record_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sources, "SOURCES", [Source("b.pdf", "https://example.test/b.pdf", kept=False)]
    )
    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=pdfs("application/pdf"))
    )
    fetch(tmp_path / "sources")
    assert [path.name for path in (tmp_path / "sources").iterdir()] == [RECORD]


def test_fetch_refuses_a_target_whose_parent_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx, "Client", answering(unreachable))
    with pytest.raises(FileNotFoundError, match="does not exist"):
        fetch(tmp_path / "evals" / "sources")
    assert list(tmp_path.iterdir()) == []


def unreachable(request: httpx.Request) -> httpx.Response:
    raise AssertionError("fetch reached the network")


def committed_bytes(failing: str | None = None) -> Any:
    """Each committed kept source's bytes; the source named failing answers 503."""
    by_url = {
        source.url: (SOURCES_DIR / source.name).read_bytes()
        for source in SOURCES
        if source.kept
    }

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == failing:
            return httpx.Response(503)
        return httpx.Response(
            200,
            content=by_url.get(str(request.url), b"%PDF-other"),
            headers={"content-type": "application/pdf"},
        )

    return answering(respond)


def hashes(directory: Path) -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.iterdir()
    }


def test_a_failed_download_leaves_the_archive_unchanged(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = hashes(archive)
    monkeypatch.setattr(httpx, "Client", committed_bytes(failing=SOURCES[2].url))
    with pytest.raises(httpx.HTTPStatusError):
        fetch(archive)
    assert hashes(archive) == before


def test_fetch_refuses_bytes_other_than_the_recorded_ones(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = hashes(archive)
    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=pdfs("application/pdf"))
    )
    with pytest.raises(ValueError, match="other bytes than sources.json"):
        fetch(archive)
    assert hashes(archive) == before
