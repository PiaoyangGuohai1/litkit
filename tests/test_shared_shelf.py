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
