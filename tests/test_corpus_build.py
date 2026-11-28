import json
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from test_corpus_comparison import ARM_DIRECTORIES

from dispute_casework import corpus_build
from dispute_casework.corpus import (
    DEFAULT_SNAPSHOT_DIR,
    HTML,
    PART,
    SNAPSHOT_DIR,
    XML,
    chunk_contents,
    read_corpus,
    sha256,
    verified_manifest,
)
from dispute_casework.corpus_build import (
    chunks_jsonl,
    corpus_chunks,
    embed_corpus,
    fetch,
)
from dispute_casework.database import DatabaseSettings
from dispute_casework.ecfr import PARSER_VERSION, Paragraph, parse_part
from dispute_casework.foundry import FoundrySettings
from dispute_casework.procedures import PROCEDURES_DIR, read_procedures

SETTINGS = FoundrySettings(endpoint="https://unused", key="k")
# The day after the committed procedures were reviewed.
TODAY = date(2026, 11, 28)
REPOSITORY = Path(__file__).parents[1]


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


def test_fetch_refuses_a_snapshot_directory_that_holds_a_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    before = {path.name: sha256(path) for path in directory.iterdir()}
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=ecfr(200)))
    with pytest.raises(ValueError, match="already holds a manifest"):
        fetch(directory)
    assert {path.name: sha256(path) for path in directory.iterdir()} == before


def test_fetch_refuses_a_target_whose_parent_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respond = Mock(side_effect=AssertionError("fetch reached the network"))
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=transport))
    with pytest.raises(FileNotFoundError, match="does not exist"):
        fetch(tmp_path / "corpus" / "ecfr" / "2023-04-19")
    assert list(tmp_path.iterdir()) == []


# Run with subprocess.run(cwd=...) in another directory, with every request
# refused by the stub transport.
ELSEWHERE = """
import functools, runpy, sys
from pathlib import Path
import httpx

def refuse(request):
    raise AssertionError("reached the network")

httpx.Client = functools.partial(httpx.Client, transport=httpx.MockTransport(refuse))
command = sys.argv[1]
if command == "read":
    from dispute_casework.corpus import read_corpus
    print(len(read_corpus(Path(sys.argv[2]))[1]))
else:
    sys.argv = sys.argv[1:]
    runpy.run_module(f"dispute_casework.{command}", run_name="__main__")
"""


@pytest.mark.parametrize(
    "command", [["corpus_build", "fetch"], ["sources"]], ids=["fetch", "sources"]
)
def test_a_download_from_another_directory_is_refused_before_any_request(
    tmp_path: Path, command: list[str]
) -> None:
    finished = subprocess.run(
        [sys.executable, "-c", ELSEWHERE, *command],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert finished.returncode == 1
    assert "FileNotFoundError" in finished.stderr
    assert "reached the network" not in finished.stderr
    assert list(tmp_path.iterdir()) == []


def test_a_snapshot_named_by_its_absolute_path_is_read_from_another_directory(
    tmp_path: Path,
) -> None:
    finished = subprocess.run(
        [sys.executable, "-c", ELSEWHERE, "read", str(DEFAULT_SNAPSHOT_DIR.resolve())],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert (finished.returncode, finished.stdout) == (0, "1862\n")


def test_interrupted_embed_leaves_the_snapshot_matching_its_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, directory)
    monkeypatch.setattr(
        corpus_build, "embed", Mock(side_effect=RuntimeError("interrupted"))
    )
    target = tmp_path / "format-2"
    with pytest.raises(RuntimeError, match="interrupted"):
        embed_corpus(directory, target, SETTINGS, PROCEDURES_DIR, "2", TODAY)
    verified_manifest(directory)
    assert not target.exists()


@pytest.mark.parametrize(
    ("arguments", "snapshot"),
    [([], DEFAULT_SNAPSHOT_DIR), (["corpus/ecfr/2023-04-19"], SNAPSHOT_DIR)],
    ids=["default", "named"],
)
def test_load_command_reads_database_url_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, arguments: list[str], snapshot: Path
) -> None:
    url = "postgresql://casework:secret@db:5432/casework"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("FOUNDRY_ENDPOINT", "https://unused")
    monkeypatch.setattr(sys, "argv", ["corpus_build", "load", *arguments])
    load = Mock()
    monkeypatch.setattr(corpus_build, "load", load)
    corpus_build.main()
    load.assert_called_once_with(
        DatabaseSettings(url=url),
        snapshot,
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
    monkeypatch.setattr(
        corpus_build,
        "embed",
        Mock(side_effect=AssertionError("embedded with a source file unlisted")),
    )
    parse = Mock(return_value=[])
    monkeypatch.setattr(corpus_build, "parse_part", parse)
    procedures = tmp_path / "procedures"
    procedures.mkdir()
    with pytest.raises(ValueError, match=f"{unlisted} has no sha256"):
        embed_corpus(directory, tmp_path / "format-2", SETTINGS, procedures, "2", TODAY)
    parse.assert_not_called()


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
        embed_corpus(directory, tmp_path / "format-2", SETTINGS, procedures, "2", TODAY)
    embed.assert_not_called()


def test_embed_refuses_a_repeated_paragraph_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid procedure files cannot repeat an ID, so the records are stubbed."""
    paragraph = Paragraph("1005.11(c)(1)", "1005", "1005.11", "procedure", ("t",), "x")
    repeated = Mock(paragraphs=Mock(return_value=[paragraph]))
    monkeypatch.setattr(corpus_build, "read_procedures", Mock(return_value=[repeated]))
    monkeypatch.setattr(
        corpus_build,
        "embed",
        Mock(side_effect=AssertionError("embedded a corpus with a repeated ID")),
    )
    with pytest.raises(ValueError, match=r"more than once: \['1005.11\(c\)\(1\)'\]"):
        embed_corpus(
            SNAPSHOT_DIR, tmp_path / "format-2", SETTINGS, PROCEDURES_DIR, "2", TODAY
        )


def zero_vectors(settings: FoundrySettings, texts: list[str]) -> list[list[float]]:
    return [[0.0] * 1536 for _ in texts]


@pytest.mark.parametrize("content_format", ["1", "2"])
def test_embed_writes_the_content_format_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_format: str
) -> None:
    monkeypatch.setattr(corpus_build, "embed", zero_vectors)
    target = tmp_path / f"format-{content_format}"
    embed_corpus(SNAPSHOT_DIR, target, SETTINGS, PROCEDURES_DIR, content_format, TODAY)
    paragraphs = parse_part(
        (SNAPSHOT_DIR / XML).read_bytes(), (SNAPSHOT_DIR / HTML).read_bytes()
    )
    for procedure in read_procedures(
        PROCEDURES_DIR, {paragraph.paragraph_id for paragraph in paragraphs}
    ):
        paragraphs += procedure.paragraphs(PART)
    manifest, chunks, _ = read_corpus(target)
    assert manifest["content_format_version"] == content_format
    assert {path.name for path in (target / "procedures").iterdir()} == {
        path.name for path in PROCEDURES_DIR.glob("*.toml")
    }
    assert [chunk["content"] for chunk in chunks] == chunk_contents(
        paragraphs, content_format
    )


def test_format_1_through_the_command_keeps_the_step_2_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(corpus_build, "embed", zero_vectors)
    embed_corpus(
        SNAPSHOT_DIR, tmp_path / "format-1", SETTINGS, PROCEDURES_DIR, "1", TODAY
    )
    _, step_2, _ = read_corpus(SNAPSHOT_DIR)
    _, format_1, _ = read_corpus(tmp_path / "format-1")
    assert [
        chunk["content"]
        for chunk in format_1
        if chunk["source"] in ("regulation", "commentary")
    ] == [chunk["content"] for chunk in step_2]


def test_embed_leaves_the_source_snapshot_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "snapshot"
    shutil.copytree(SNAPSHOT_DIR, source)
    before = {path.name: sha256(path) for path in source.iterdir() if path.is_file()}
    monkeypatch.setattr(corpus_build, "embed", zero_vectors)
    embed_corpus(source, tmp_path / "format-2", SETTINGS, PROCEDURES_DIR, "2", TODAY)
    monkeypatch.setattr(
        corpus_build,
        "embed",
        Mock(side_effect=AssertionError("embedded for the source snapshot")),
    )
    with pytest.raises(ValueError, match="is the source snapshot"):
        embed_corpus(source, source / ".", SETTINGS, PROCEDURES_DIR, "2", TODAY)
    assert {
        path.name: sha256(path) for path in source.iterdir() if path.is_file()
    } == before


def test_embed_command_writes_the_named_format_into_the_named_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FOUNDRY_ENDPOINT", "https://unused")
    monkeypatch.setattr(sys, "argv", ["corpus_build", "embed", "1", "out/format-1"])
    embed = Mock()
    monkeypatch.setattr(corpus_build, "embed_corpus", embed)
    corpus_build.main()
    embed.assert_called_once_with(
        SNAPSHOT_DIR,
        Path("out/format-1"),
        FoundrySettings(endpoint="https://unused"),
        PROCEDURES_DIR,
        "1",
        datetime.now(UTC).date(),
    )


@pytest.mark.parametrize("arm", ["N1", "N2"])
def test_every_committed_arm_is_its_recorded_content_format(arm: str) -> None:
    directory = REPOSITORY / ARM_DIRECTORIES[arm]
    manifest = verified_manifest(directory)
    assert manifest["parser_version"] == PARSER_VERSION
    chunks, rendered = corpus_chunks(
        directory, directory / "procedures", manifest["content_format_version"]
    )
    assert (directory / "chunks.jsonl").read_text(encoding="utf-8") == chunks_jsonl(
        chunks
    )
    assert rendered == manifest


def test_embed_refuses_a_procedure_reviewed_after_the_embeds_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        corpus_build,
        "embed",
        Mock(side_effect=AssertionError("embedded a review dated after the embed")),
    )
    with pytest.raises(ValueError, match="reviewed after 2026-11-26"):
        embed_corpus(
            SNAPSHOT_DIR,
            tmp_path / "early",
            SETTINGS,
            PROCEDURES_DIR,
            "2",
            date(2026, 11, 26),
        )
    monkeypatch.setattr(corpus_build, "embed", zero_vectors)
    embed_corpus(
        SNAPSHOT_DIR,
        tmp_path / "same-day",
        SETTINGS,
        PROCEDURES_DIR,
        "2",
        date(2026, 11, 27),
    )
