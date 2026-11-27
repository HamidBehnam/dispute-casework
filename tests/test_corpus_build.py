import json
import shutil
import sys
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from dispute_casework import corpus_build
from dispute_casework.corpus import SNAPSHOT_DIR, verified_manifest
from dispute_casework.corpus_build import embed_corpus, fetch
from dispute_casework.database import DatabaseSettings
from dispute_casework.foundry import FoundrySettings
from dispute_casework.procedures import PROCEDURES_DIR


def ecfr(renderer_status: int) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("title-12.xml"):
            return httpx.Response(200, content=b"<DIV5/>")
        if request.url.path.endswith("title-12.json"):
            return httpx.Response(
                200, json={"meta": {"latest_amendment_date": "2023-04-19"}}
            )
        if "chapter" not in request.url.params:
            by_chapter = request.url.copy_add_param("chapter", "X")
            return httpx.Response(302, headers={"location": str(by_chapter)})
        return httpx.Response(renderer_status, content=b"<div/>")

    return httpx.MockTransport(respond)


def test_fetch_stores_both_source_files_and_where_they_came_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=ecfr(200)))
    directory = tmp_path / "snapshot"
    fetch(directory)
    manifest = verified_manifest(directory)
    assert set(manifest["files"]) == {"part-1005.xml", "part-1005.html"}
    assert (directory / "part-1005.xml").read_bytes() == b"<DIV5/>"
    assert (directory / "part-1005.html").read_bytes() == b"<div/>"
    assert manifest["sources"]["part-1005.xml"].endswith("/title-12.xml?part=1005")
    assert "chapter=X" in manifest["sources"]["part-1005.html"]
    assert manifest["latest_amendment_date"] == "2023-04-19"
    assert manifest["pin"]["reason"] == corpus_build.PIN_REASON


def test_fetch_writes_nothing_when_a_source_answers_with_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=ecfr(503)))
    directory = tmp_path / "snapshot"
    with pytest.raises(httpx.HTTPStatusError):
        fetch(directory)
    assert not directory.exists()


def test_interrupted_embed_leaves_the_snapshot_matching_its_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    monkeypatch.setattr(
        corpus_build, "chunk_contents", lambda paragraphs: [p.text for p in paragraphs]
    )
    monkeypatch.setattr(
        corpus_build, "embed", Mock(side_effect=RuntimeError("interrupted"))
    )
    with pytest.raises(RuntimeError, match="interrupted"):
        embed_corpus(
            directory, FoundrySettings(endpoint="https://unused", key="k"), tmp_path
        )
    verified_manifest(directory)


def test_load_command_reads_database_url_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "postgresql://casework:secret@db:5432/casework"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("FOUNDRY_ENDPOINT", "https://unused")
    monkeypatch.setattr(sys, "argv", ["corpus_build", "load"])
    load = Mock()
    monkeypatch.setattr(corpus_build, "load", load)
    corpus_build.main()
    load.assert_called_once_with(
        DatabaseSettings(url=url),
        SNAPSHOT_DIR,
        FoundrySettings(endpoint="https://unused"),
    )
    assert repr(DatabaseSettings(url=url)).count("secret") == 0


@pytest.mark.parametrize("unlisted", ["part-1005.xml", "part-1005.html"])
def test_embed_refuses_a_source_file_the_manifest_does_not_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unlisted: str
) -> None:
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    del manifest["files"][unlisted]
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    embed = Mock(return_value=[])
    monkeypatch.setattr(corpus_build, "embed", embed)
    parse = Mock(return_value=[])
    monkeypatch.setattr(corpus_build, "parse_part", parse)
    procedures = tmp_path / "procedures"
    procedures.mkdir()
    with pytest.raises(ValueError, match=f"{unlisted} has no sha256"):
        embed_corpus(
            directory, FoundrySettings(endpoint="https://unused", key="k"), procedures
        )
    parse.assert_not_called()
    embed.assert_not_called()


def test_embed_refuses_a_procedure_that_has_not_been_reviewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    procedures = tmp_path / "procedures"
    procedures.mkdir()
    reviewed = (PROCEDURES_DIR / "error-resolution-notice.toml").read_text("utf-8")
    (procedures / "error-resolution-notice.toml").write_text(
        "".join(
            line
            for line in reviewed.splitlines(keepends=True)
            if not line.startswith("reviewed_on = ")
        ),
        encoding="utf-8",
    )
    embed = Mock(return_value=[])
    monkeypatch.setattr(corpus_build, "embed", embed)
    with pytest.raises(ValueError, match="procedures not yet reviewed"):
        embed_corpus(
            directory, FoundrySettings(endpoint="https://unused", key="k"), procedures
        )
    embed.assert_not_called()
