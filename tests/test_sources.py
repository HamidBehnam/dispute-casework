import shutil
from functools import partial
from pathlib import Path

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
    with pytest.raises(ValueError, match="answered text/html"):
        fetch(tmp_path)
    assert list(tmp_path.iterdir()) == []
