"""A portable shelf must keep the paper and its notes together across both readers."""
import json

import pytest

from litkit.config import load_config
from litkit.shelf import store
from litkit.shelf.evidence import export_evidence
from litkit.shelf.review_html import extract_review_html_state, update_review_html_annotations


def page(meta, annotations, product="docrev"):
    return (
        f'<script id="{product}-meta" type="application/json">{json.dumps(meta)}</script>'
        f'<script id="{product}-annotations" type="application/json">{json.dumps(annotations)}</script>'
    )


def test_explicit_shared_shelf_directory(tmp_path):
    shared = tmp_path / "shared"
    env = {"PAPER_LIBRARY_DIR": str(shared)}
    assert load_config(env=env, home=tmp_path).shelf.dir == shared
    env["LITKIT_SHELF_DIR"] = str(tmp_path / "personal")
    assert load_config(env=env, home=tmp_path).shelf.dir == tmp_path / "personal"
    assert load_config(shelf_dir=shared, env=env, home=tmp_path).shelf.dir == shared


def test_reader_headings_keep_anchors_when_annotated():
    from litkit.shelf.markdown_blocks import parse_markdown_blocks

    source = "# A {==result==}{>>private note<<}\r\n\r\nBody.\r\n\r\n# A result\r\n"
    blocks = parse_markdown_blocks(source)
    assert [b.anchor for b in blocks if b.kind == "heading"] == ["a-result", "a-result-1"]
    assert all(source[b.start:b.end] == b.raw for b in blocks)


@pytest.mark.parametrize("guide", ["card.md", "bundle/reading_guide.md"])
def test_guide_and_notes_survive_reindex(tmp_path, guide):
    directory = store.ensure_shelf_layout(tmp_path / "shelf")
    paper = tmp_path / "papers/demo"
    (paper / "bundle").mkdir(parents=True)
    (paper / "paper.pdf").touch()
    (paper / guide).write_text("中文导读里的独特短语", encoding="utf-8")
    store.save_shelf_records([store.PaperRecord("demo", source_pdf=str(paper / "paper.pdf"))], directory)
    store.sync_paper_annotations("demo", [{"id": 1, "note": "independent note"}], shelf_dir=directory)
    for query in ("独特短语", "independent note"):
        assert query in store.search_shelf_fts(query, directory)["demo"]
    (paper / guide).unlink()
    store.rebuild_fts_index(shelf_dir=directory)
    assert store.search_shelf_fts("独特短语", directory) == {}


def test_first_query_recovers_incomplete_index(tmp_path):
    directory = store.ensure_shelf_layout(tmp_path)
    store.save_shelf_records([store.PaperRecord("demo", title="Example title")], directory)
    store.get_fts_db_path(directory).touch()
    assert store.search_shelf_fts("Example", directory) == {"demo": ""}


def test_local_fulltext_ingest_keeps_the_paper_guide(tmp_path):
    from litkit.pipeline import ingest_target

    shelf = tmp_path / "shelf"
    source = tmp_path / "fulltext.xml"
    source.write_text("<article><body><p>" + "Example content. " * 30 + "</p></body></article>")
    (tmp_path / "card.md").write_text("A searchable local guide.")
    result = ingest_target(source, shelf_dir=shelf, no_translate=True)
    assert list(store.search_shelf_fts("searchable", shelf)) == [result["paper_id"]]


def test_search_excludes_another_papers_notes(tmp_path):
    directory = store.ensure_shelf_layout(tmp_path)
    record = store.PaperRecord("demo", title="Correct title", doi="10.1000/demo")
    store.save_shelf_records([record], directory)
    notes = {"paper_id": "demo", "doi": "10.1000/other", "annotations": [{"note": "alien"}]}
    (directory / "notes/demo.json").write_text(json.dumps(notes), encoding="utf-8")
    store.rebuild_fts_index(shelf_dir=directory)
    assert store.search_shelf_fts("alien", directory) == {}
    assert store.search_shelf_fts("Correct", directory) == {"demo": ""}


def test_register_updates_metadata_without_erasing_annotations(tmp_path, monkeypatch):
    directory = store.ensure_shelf_layout(tmp_path)
    rec = store.PaperRecord("demo", title="Original", doi="10.1000/demo")
    store.save_shelf_records([rec], directory)
    notes = [{"id": 1, "note": "Keep this note."}]
    store.sync_paper_annotations("demo", notes, shelf_dir=directory)
    rebuild = store.rebuild_fts_index
    calls = []

    def counted(*args, **kwargs):
        calls.append(1)
        rebuild(*args, **kwargs)

    monkeypatch.setattr(store, "rebuild_fts_index", counted)
    updated = store.register_ingested_paper(paper_id="demo", title="Revised", shelf_dir=directory)
    assert updated.notes_count == "1"
    assert export_evidence("demo", shelf_dir=directory)["annotations"] == notes
    assert len(calls) == 1
    with pytest.raises(ValueError, match="DOI"):
        store.register_ingested_paper(paper_id="demo", title="Other", doi="10.1000/other", shelf_dir=directory)
    assert store.load_shelf_records(directory)[0].title == "Revised"


def test_ingest_failure_restores_page_index_and_project_link(tmp_path, monkeypatch):
    from litkit.parse.pdf_to_html import build_and_ingest_paper_html

    directory = tmp_path / "shelf"
    source = tmp_path / "demo.md"
    source.write_text("# Initial title\n\nFirst edition.", encoding="utf-8")
    result = build_and_ingest_paper_html(source, shelf_dir=directory, en_only=True)
    pid = result["paper_id"]
    store.sync_paper_annotations(pid, [{"id": 1, "note": "First edition"}], shelf_dir=directory)
    original = {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}
    source.write_text("# Initial title\n\nRevised edition.", encoding="utf-8")
    link = tmp_path / "second.html"

    def interrupted(*args, **kwargs):
        raise OSError("failed to index")

    with monkeypatch.context() as patch:
        patch.setattr(store, "rebuild_fts_index", interrupted)
        with pytest.raises(OSError, match="failed to index"):
            build_and_ingest_paper_html(source, shelf_dir=directory, local_link_path=link, en_only=True)
    assert not link.is_symlink()
    assert all(p.read_bytes() == old for p, old in original.items())
    build_and_ingest_paper_html(source, shelf_dir=directory, local_link_path=link, en_only=True)
    assert link.is_symlink() and "Revised edition" in link.read_text(encoding="utf-8")
    assert export_evidence(pid, shelf_dir=directory)["annotations"][0]["note"] == "First edition"


def test_concurrent_editor_keeps_the_latest_notes_during_reingest(tmp_path, monkeypatch):
    from litkit.parse import pdf_to_html

    source = tmp_path / "demo.md"
    source.write_text("# My paper\n\nText.", encoding="utf-8")
    directory = tmp_path / "shared"
    first = pdf_to_html.build_and_ingest_paper_html(source, shelf_dir=directory, en_only=True)
    pid = first["paper_id"]
    new_notes = [{"id": 1, "note": "Added during rendering"}]
    render = pdf_to_html.build_paper_html

    def edit_while_rendering(*args, **kwargs):
        result = render(*args, **kwargs)
        store.sync_paper_annotations(pid, new_notes, shelf_dir=directory)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(pdf_to_html, "build_paper_html", edit_while_rendering)
        with pytest.raises(ValueError, match="changed during ingestion"):
            pdf_to_html.build_and_ingest_paper_html(source, shelf_dir=directory, en_only=True)
    assert export_evidence(pid, shelf_dir=directory)["annotations"] == new_notes
    pdf_to_html.build_and_ingest_paper_html(source, shelf_dir=directory, en_only=True)
    assert export_evidence(pid, shelf_dir=directory)["annotations"] == new_notes


def test_ingest_preserves_unrelated_project_files(tmp_path):
    from litkit.parse.pdf_to_html import build_and_ingest_paper_html

    source = tmp_path / "demo.md"
    source.write_text("# Demo\n\nText.", encoding="utf-8")
    link = tmp_path / "demo.review.html"
    link.write_text("User document", encoding="utf-8")
    with pytest.raises(ValueError):
        build_and_ingest_paper_html(source, shelf_dir=tmp_path / "shelf", en_only=True)
    assert link.read_text(encoding="utf-8") == "User document"
    assert not store.load_shelf_records(tmp_path / "shelf")


def test_repair_rolls_back_sidecars_and_rebuilds_once(tmp_path, monkeypatch):
    directory = store.ensure_shelf_layout(tmp_path)
    records = [store.PaperRecord(key) for key in ("first", "second")]
    store.save_shelf_records(records, directory)
    for record in records:
        body = page({"paper_id": record.paper_id}, [{"id": 1, "note": "Recover me"}])
        (directory / "html" / f"{record.paper_id}.html").write_text(body, encoding="utf-8")
    original = (directory / "INDEX.tsv").read_bytes()
    rebuild = store.rebuild_fts_index
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(1)
        raise OSError("failed to index")

    monkeypatch.setattr(store, "rebuild_fts_index", interrupted)
    with pytest.raises(OSError, match="failed to index"):
        store.check_and_repair_shelf(directory)
    assert not list((directory / "notes").iterdir())
    assert (directory / "INDEX.tsv").read_bytes() == original

    def counted(*args, **kwargs):
        calls.append(1)
        rebuild(*args, **kwargs)

    monkeypatch.setattr(store, "rebuild_fts_index", counted)
    assert store.check_and_repair_shelf(directory)["ok"]
    assert len(calls) == 2
    assert {p.stem for p in (directory / "notes").glob("*.json")} == {"first", "second"}


def test_conflicting_tags_are_never_rewritten():
    first = page({"paper_id": "first"}, [])
    second = page({"paper_id": "second"}, [], "litkit")
    for html in [first + second, first.replace("docrev-meta", "litkit-meta")]:
        with pytest.raises(ValueError):
            update_review_html_annotations(html, [{"id": "a", "note": "test"}])


def test_shared_shelf_rejects_foreign_sidecar_and_html(tmp_path):
    shelf = store.ensure_shelf_layout(tmp_path)
    rec = store.PaperRecord("abc", doi="10.1000/abc", title="Example")
    store.save_shelf_records([rec], shelf)
    target = shelf / "html/abc.html"
    notes = [{"id": "a", "note": "belongs elsewhere"}]
    target.write_text(page({"paper_id": "abc", "doi": "10.1000/xyz"}, notes))
    with pytest.raises(ValueError, match="paper|DOI"):
        export_evidence("abc", shelf_dir=shelf)
    original = target.read_bytes()
    with pytest.raises(ValueError, match="paper|DOI"):
        store.sync_paper_annotations("abc", [], shelf_dir=shelf)
    assert target.read_bytes() == original
    target.write_text(page({"paper_id": "abc", "doi": rec.doi}, []))
    sidecar = shelf / "notes/abc.json"
    sidecar.write_text(json.dumps({"paper_id": "xyz", "annotations": notes}))
    with pytest.raises(ValueError, match="paper"):
        store.load_existing_shelf_annotations("abc", shelf_dir=shelf)
    with pytest.raises(ValueError, match="paper"):
        store.sync_paper_annotations("abc", [], shelf_dir=shelf)
    assert sidecar.is_file()


def test_annotation_ids_and_pages_survive_reingest(tmp_path):
    shelf = store.ensure_shelf_layout(tmp_path)
    meta = {"paper_id": "a", "doi": "10.1000/a"}
    entries = [{"id": n, "page": 1, "note": "same text"} for n in (0, 1)]
    entries.extend({"page": n, "note": "older note"} for n in (2, 3))
    (shelf / "html/a.html").write_text(page(meta, entries))
    foreign = tmp_path / "legacy.html"
    foreign.write_text(page({"paper_id": "b"}, [{"id": 2, "note": "foreign"}]))
    merged, _ = store.load_existing_shelf_annotations("a", shelf_dir=shelf, legacy_html_paths=[foreign])
    assert merged == entries
    html = update_review_html_annotations(page(meta, []), merged)
    assert "docrev-annotations" in html
    assert extract_review_html_state(html, strict=True) == (meta, entries)


def test_shelf_batch_write_failure_and_retry(tmp_path, monkeypatch):
    directory = store.ensure_shelf_layout(tmp_path)
    original = [{"id": "a", "note": "first"}]
    updated = [{"id": "b", "note": "second"}]
    store.save_shelf_records([store.PaperRecord("report")], directory)
    html = directory / "html/report.html"
    html.write_text(page({"paper_id": "report"}, []))
    store.sync_paper_annotations("report", original, shelf_dir=directory)
    files = [html, directory / "notes/report.json", directory / "notes/report.md", directory / "INDEX.tsv"]
    before = [path.read_bytes() for path in files]
    replace = type(html).replace

    def fail_once(path, target):
        if target == html:
            monkeypatch.setattr(type(html), "replace", replace)
            raise OSError("write interrupted")
        return replace(path, target)

    monkeypatch.setattr(type(html), "replace", fail_once)
    with pytest.raises(OSError, match="interrupted"):
        store.sync_paper_annotations("report", updated, shelf_dir=directory)
    assert [path.read_bytes() for path in files] == before
    store.sync_paper_annotations("report", updated, shelf_dir=directory)
    assert export_evidence("report", shelf_dir=directory)["annotations"] == updated
    assert extract_review_html_state(html.read_text())[1] == updated


def test_different_paper_in_html_blocks_index_sidecar_export(tmp_path):
    directory = store.ensure_shelf_layout(tmp_path)
    store.save_shelf_records([store.PaperRecord("a", doi="10.1000/one")], directory)
    (directory / "html/a.html").write_text(page({"paper_id": "a", "doi": "10.1000/two"}, []))
    (directory / "notes/a.json").write_text(json.dumps({"paper_id": "a", "annotations": []}))
    with pytest.raises(ValueError, match="DOI"):
        export_evidence("a", shelf_dir=directory)


def test_legacy_page_inherits_doi_only_at_its_registered_location(tmp_path):
    directory = store.ensure_shelf_layout(tmp_path / "shared")
    store.save_shelf_records([store.PaperRecord("a", title="Example", doi="10.1000/one")], directory)
    target = directory / "html/a.html"
    target.write_text(page({"paper_id": "a"}, [{"id": 1, "note": "saved locally"}]))
    link = tmp_path / "paper.html"
    link.symlink_to(target)
    copy = tmp_path / "a.html"
    copy.write_bytes(target.read_bytes())
    assert export_evidence(copy, shelf_dir=directory)["doi"] is None
    for key in ("a", target, link):
        result = export_evidence(key, shelf_dir=directory)
        assert result["doi"] == "10.1000/one" and result["title"] == "Example"
        assert result["annotations"][0]["note"] == "saved locally"
    target.write_text(page({"paper_id": "b"}, []))
    with pytest.raises(ValueError, match="paper"):
        export_evidence(link, shelf_dir=directory)


def test_two_saves_preserve_both_paper_counts(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    directory = store.ensure_shelf_layout(tmp_path)
    store.save_shelf_records([store.PaperRecord("abc"), store.PaperRecord("def")], directory)

    def save(key):
        annotations = [{"id": "a", "note": key}]
        store.sync_paper_annotations(key, annotations, shelf_dir=directory)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(save, ["abc", "def"]))
    assert {r.paper_id: r.notes_count for r in store.load_shelf_records(directory)} == {"abc": "1", "def": "1"}


def test_shelf_index_failure_restores_paper_and_notes(tmp_path, monkeypatch):
    directory = store.ensure_shelf_layout(tmp_path)
    store.save_shelf_records([store.PaperRecord("abc")], directory)
    (directory / "html/abc.html").write_text(page({"paper_id": "abc"}, []))
    original = {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    def fail(*args, **kwargs):
        raise OSError("cannot index")

    monkeypatch.setattr(store, "rebuild_fts_index", fail)
    with pytest.raises(OSError, match="cannot index"):
        store.sync_paper_annotations("abc", [{"id": 1, "note": "new"}], shelf_dir=directory)
    assert {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()} == original
