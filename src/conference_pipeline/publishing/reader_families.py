"""Build a release's reader families: catalog, topic papers, statistics, narratives, limitations.

v6.0-Public-Release Phase 6, part 6a (spec ``notes/phase-6-spec.md`` sections 6.1-6.4). The
exporter copies only files that exist under a family's ``private_path``, so the reader content
a site and the hub need is materialized first, into
``storage/release-staging/<bundle_id>/``, which a manifest family then exports.

A workspace declares its sources in ``storage/release/reader_sources.json``:

- ``catalog``: ``{"adapter": "corpus_inventory" | "openreview_accepted_papers" | "none", "path": ...}``;
- ``statistics``: ``{"path": <corpus_statistics.json>}`` or ``{"inventory": <corpus_inventory.json>}``;
- ``topics``: ``{"validation": <folder of topic reference validation files>}``;
- ``narratives``: ``{"dir": "analysis", "pattern": "[0-9][0-9]_*.md"}``;
- ``limitations``: ``{"path": <limitations source>}``;
- ``d11_note``: optional text for the statistics.

Everything is built in memory first; a refusal (``ReaderFamiliesError``) writes nothing.
"""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import json
import os
import os.path as os_path
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, urlparse

from conference_pipeline._security.private_markers import has_publishing_marker, redact_publishing_markers
from conference_pipeline.publishing.pdf_regeneration import PdfRegenerationError, regenerate_deck_pdfs

SOURCES_PATH = Path("storage") / "release" / "reader_sources.json"
STAGING_DIR = Path("storage") / "release-staging"
ROW_SCHEMA_PATH = Path(__file__).resolve().parents[3] / "docs" / "public_catalog_row.schema.json"
PAPER_FAMILIES = {"paper_text": "main", "workshop_paper_text": "workshop"}
SPEECH_FAMILY = "speech_transcript"
UNRESOLVED_TEXT_KINDS = ("duplicate_copy",)
# Display names for the talk kinds the sources spell (Phase 5.1 D4: carried as spelled, mapped
# for display here). An unknown kind shows its own spelling.
TALK_DISPLAY_NAMES = {
    "oral": "Oral",
    "poster": "Poster",
    "workshop": "Workshop",
    "keynote": "Keynote",
    "invited-talk": "Invited talk",
    "tutorial": "Tutorial",
    "competition": "Competition",
    "expo_talk_panel": "Expo talk / panel",
    "expo_workshop": "Expo workshop",
    "expo": "Expo",
    "test_of_time": "Test of time",
    "test-of-time": "Test of time",
    "hinton_award": "Award lecture",
    "welcome_remarks": "Welcome remarks",
    "town-hall": "Town hall",
    "session": "Session",
    "affinity-event": "Affinity event",
    "other-recorded": "Other recorded session",
    "unspecified": "Unspecified",
}
SAFE_BUNDLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
URL_BY_PREFIX = {
    "openreview": "https://openreview.net/forum?id={}",
    "arxiv": "https://arxiv.org/abs/{}",
}


class ReaderFamiliesError(ValueError):
    """A source is missing or malformed, or a row or limitation fails its contract."""

    def __init__(self, code: str, subject: str = "") -> None:
        super().__init__(f"{code}: {subject}" if subject else code)
        self.code = code
        self.subject = subject


@dataclass(frozen=True)
class ReaderFamiliesResult:
    out: Path
    rows: int
    excluded: int
    unresolved_topic_references: int
    files: tuple[str, ...]
    excluded_pdfs: tuple[str, ...] = ()
    # v6.0 Phase 9: paper, full-text and slide files hard-linked into staging, and the
    # catalog rows whose recorded source file is gone from disk.
    linked: int = 0
    missing_sources: int = 0


def talk_display_name(kind: str) -> str:
    return TALK_DISPLAY_NAMES.get(kind, kind)


def _read_json(path: Path, what: str) -> Any:
    if not path.is_file():
        raise ReaderFamiliesError(f"{what}_missing", path.as_posix())
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReaderFamiliesError(f"{what}_invalid", path.as_posix()) from exc


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _dump(payload: Any) -> str:
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _reason(value: Any) -> str | None:
    reason = value.get("reason") if isinstance(value, dict) else value
    return reason.strip() if isinstance(reason, str) and reason.strip() else None


# --- catalog ------------------------------------------------------------------------


def official_url(paper_id: str, own: Any = None) -> str | None:
    """The paper's official copy: derived from a stable id, else the record's own https link."""
    prefix, _, bare = paper_id.partition(":")
    template = URL_BY_PREFIX.get(prefix)
    if template and bare:
        return template.format(bare)
    if isinstance(own, str) and own.startswith("https://"):
        return own
    return None


def _validate_row(row: Mapping[str, Any]) -> None:
    import jsonschema

    schema = json.loads(ROW_SCHEMA_PATH.read_text(encoding="utf-8"))
    try:
        jsonschema.validate(dict(row), schema)
    except jsonschema.ValidationError as exc:
        raise ReaderFamiliesError("catalog_row_invalid", f"{row.get('paper_id')}: {exc.message}") from exc


def _unit_urls(workspace: Path, payload: Mapping[str, Any]) -> dict[tuple[str, str], str]:
    """Each unit's own page, by ``(unit file, unit_id)``, from the unit files the inventory's
    records were read from (``*.jsonl`` under the workspace). Only a public https link counts
    (6b, ICLR 2025: workshop papers listed on their workshop's own site). Two files may reuse a
    unit id, so a record looks in its own file; one file giving a unit two links refuses
    (review phase-6b-r1 F4)."""
    urls: dict[tuple[str, str], str] = {}
    paths = {str(r.get("source_path") or "") for r in payload.get("artifact_records") or [] if isinstance(r, Mapping)}
    for rel in sorted(p for p in paths if p.endswith(".jsonl")):
        path = workspace / rel
        if not path.is_file() or not path.resolve().is_relative_to(workspace.resolve()):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                unit = json.loads(line)
            except json.JSONDecodeError:
                continue
            link = _https(unit.get("url")) if isinstance(unit, Mapping) else None
            if link and unit.get("unit_id"):
                key = (rel, str(unit["unit_id"]))
                if urls.setdefault(key, link) != link:
                    raise ReaderFamiliesError("unit_link_conflict", f"{rel}: unit {unit['unit_id']}")
    return urls


def _rows_from_inventory(payload: Mapping[str, Any], unit_urls: Mapping[tuple[str, str], str] | None = None,
                         ) -> tuple[list[dict[str, Any]], list[str]]:
    records = payload.get("artifact_records")
    if not isinstance(records, list):
        raise ReaderFamiliesError("catalog_source_invalid", "artifact_records")
    rows: dict[str, dict[str, Any]] = {}
    excluded: set[str] = set()
    for record in records:
        if not isinstance(record, dict) or not record.get("paper_key"):
            continue
        key = str(record["paper_key"])
        reason = _reason(record.get("index_exclusion"))
        if reason is not None and reason not in UNRESOLVED_TEXT_KINDS:
            excluded.add(key)
            continue
        if reason is not None or record.get("kept_copy") is False:
            continue
        rows[key] = {
            "paper_id": key,
            "title": str(record.get("paper_title") or record.get("title") or ""),
            "authors": [str(a) for a in record.get("authors") or []],
            "track": str(record.get("paper_track") or record.get("track") or ""),
            "official_url": official_url(key, record.get("official_url") or _unit_url(record, unit_urls)),
            "topics": [],
        }
    return [rows[k] for k in sorted(rows) if k not in excluded], sorted(excluded - set())


def _unit_url(record: Mapping[str, Any], unit_urls: Mapping[tuple[str, str], str] | None) -> str | None:
    metadata = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
    if not metadata.get("unit_id"):
        return None
    return (unit_urls or {}).get((str(record.get("source_path") or ""), str(metadata["unit_id"])))


def _rows_from_accepted_papers(payload: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    papers = payload.get("papers") if isinstance(payload, dict) else payload
    if not isinstance(papers, list):
        raise ReaderFamiliesError("catalog_source_invalid", "papers")
    rows = []
    for paper in papers:
        if not isinstance(paper, dict) or not paper.get("id"):
            continue
        key = f"openreview:{paper['id']}"
        row = {
            "paper_id": key,
            "title": str(paper.get("title") or ""),
            "authors": [str(a) for a in paper.get("authors") or []],
            "track": str(paper.get("track") or "main"),
            "official_url": official_url(key, paper.get("forum_url")),
            "topics": [],
        }
        if paper.get("venue"):
            row["venue"] = str(paper["venue"])
        rows.append(row)
    return sorted(rows, key=lambda r: r["paper_id"]), []


@dataclass(frozen=True)
class Stage6Links:
    """Where a Stage 6 paper's identity and official link may come from (6b, CVPR 2026):
    per-paper download receipts keyed by ``note_id``, the download corpus keyed by
    ``request_key``, and a track per storage lane."""

    receipts: Mapping[str, Mapping[str, Any]]
    downloads: Mapping[str, str]
    tracks: Mapping[str, str]


NO_LINKS = Stage6Links({}, {}, {})


def _https(value: Any) -> str | None:
    """A public https link; one the release check would refuse (a Drive link, ...) is none
    (6b: CVPR workshop papers hosted on their authors' Drive)."""
    if not isinstance(value, str) or not value.startswith("https://") or has_publishing_marker(value):
        return None
    return value


EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _clean_authors(authors: Sequence[Any]) -> list[str]:
    """Author names; an entry holding an email address is malformed metadata and is dropped."""
    return [" ".join(str(a).split()) for a in authors if str(a).strip() and not EMAIL.search(str(a))]


def _stage6_receipt(record: Mapping[str, Any], key: str, links: Stage6Links) -> tuple[str, Mapping[str, Any] | None]:
    """The paper's download receipt: by the artifact id's key, else by its PDF's file name,
    which is the receipt's ``note_id`` when the id is a content hash (ICLR 2026, 6b)."""
    if key in links.receipts:
        return key, links.receipts[key]
    stem = PurePosixPath(str(record.get("source_path") or "")).stem
    if stem and stem in links.receipts:
        return stem, links.receipts[stem]
    return key, None


def _stage6_identity(record: Mapping[str, Any], links: Stage6Links = NO_LINKS) -> tuple[str, str | None] | None:
    """A Stage 6 record's paper id and own link, from the record's own fields first:

    1. an OpenReview id; 2. an event page (``site:``); 3. the paper's download receipt: an
    OpenReview receipt (no ``source``, or ``openreview``) gives ``openreview:<note_id>``,
    another gives ``proceedings:<key>`` with its html, else pdf, link; 4. the record's own
    https ``source_url``; 5. the download corpus entry for its key. ``<key>`` is the last
    ``:`` part of the artifact id. A record matching none has no stable id."""
    metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    openreview_id = record.get("openreview_id") or metadata.get("openreview_id")
    if openreview_id:
        return f"openreview:{openreview_id}", None
    item_id = record.get("item_id") or metadata.get("item_id")
    page = record.get("item_page_url") or metadata.get("item_page_url")
    if item_id:
        return f"site:{item_id}", page if isinstance(page, str) else None
    key = str(record.get("artifact_id") or "").rsplit(":", 1)[-1]
    if not key:
        return None
    key, receipt = _stage6_receipt(record, key, links)
    if receipt is not None:
        if receipt.get("source") in (None, "openreview"):
            return f"openreview:{key}", None
        return f"proceedings:{key}", (_https(receipt.get("html_url")) or _https(receipt.get("pdf_url"))
                                      or _https(receipt.get("research_source_url")))
    own = _https(record.get("source_url"))
    if own:
        return f"proceedings:{key}", own
    if key in links.downloads:
        return f"proceedings:{key}", links.downloads[key]
    return None


def _same_paper(a: Any, b: Any) -> bool | None:
    """Whether two titles name one paper (case and spacing aside); ``None`` when either is blank."""
    a, b = (re.sub(r"\s+", " ", str(x or "")).strip().casefold() for x in (a, b))
    return None if not a or not b else a == b


def _stage6_links(workspace: Path, spec: Mapping[str, Any]) -> Stage6Links:
    receipts: dict[str, Mapping[str, Any]] = {}
    if spec.get("receipts"):
        for path in sorted(workspace.glob(str(spec["receipts"]))):
            data = _read_json(path, "paper_receipt")
            if isinstance(data, Mapping) and data.get("note_id"):
                note_id = str(data["note_id"])
                # One paper accepted at two workshops has two receipts under one id, with
                # one title (CVPR 2026); two papers under one id are refused, never merged
                # into one row with the other's link (6b review r3 F7).
                if note_id in receipts and _same_paper(receipts[note_id].get("title"), data.get("title")) is False:
                    raise ReaderFamiliesError("catalog_receipt_collision", f"two papers share receipt id {note_id}")
                receipts[note_id] = data
    downloads: dict[str, str] = {}
    if spec.get("download_corpus"):
        payload = _read_json(workspace / str(spec["download_corpus"]), "download_corpus")
        for item in payload.get("program_item_results") or [] if isinstance(payload, Mapping) else []:
            urls = (item.get("acquisition_plan") or {}).get("source_urls") or [] if isinstance(item, Mapping) else []
            if item.get("request_key") and urls and _https(urls[0]):
                downloads[str(item["request_key"])] = urls[0]
    tracks = {str(k): str(v) for k, v in (spec.get("tracks") or {}).items()}
    return Stage6Links(receipts, downloads, tracks)


def _rows_from_stage6_inventory(payload: Mapping[str, Any], families: Sequence[str] | None = None,
                                links: Stage6Links = NO_LINKS) -> tuple[list[dict[str, Any]], list[str]]:
    """Papers from a Stage 6 corpus inventory, one row per paper id (review phase-6a-r1 F2).

    Stage 6 records carry no ``paper_key``: the id comes from an OpenReview id or the event
    page, and several files of one paper (its PDF, slides, poster) give one row. A record
    with neither has no stable id and is counted under ``unidentified`` by the build, never
    given a guessed one.
    """
    records = payload.get("artifact_records")
    if not isinstance(records, list):
        raise ReaderFamiliesError("catalog_source_invalid", "artifact_records")
    rows: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict) or record.get("source_family_id") not in PAPER_FAMILIES:
            continue
        if families is not None and record["source_family_id"] not in families:
            continue
        if _reason(record.get("index_exclusion")) is not None:
            continue
        identity = _stage6_identity(record, links)
        if identity is None:
            continue
        key, own = identity
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        # A record without a title or authors takes them from its receipt (ICLR 2026, 6b).
        _, receipt = _stage6_receipt(record, str(record.get("artifact_id") or "").rsplit(":", 1)[-1], links)
        receipt = receipt or {}
        row = rows.get(key)
        if row is None:
            row = rows[key] = {
                "paper_id": key,
                "title": str(record.get("paper_title") or metadata.get("paper_title") or receipt.get("title") or ""),
                "authors": [str(a) for a in record.get("authors") or metadata.get("authors") or receipt.get("authors") or []],
                "track": links.tracks.get(str(record.get("storage_lane") or ""), PAPER_FAMILIES[record["source_family_id"]]),
                "official_url": official_url(key, own),
                "topics": [],
            }
            continue
        title = str(record.get("paper_title") or metadata.get("paper_title") or receipt.get("title") or "")
        if _same_paper(title, row["title"]) is False:
            # Ids that end in one key under different namespaces, naming two papers (r3 F7).
            raise ReaderFamiliesError("catalog_id_collision", f"two papers share id {key}")
        if not row["authors"] and (record.get("authors") or metadata.get("authors")):
            row["authors"] = [str(a) for a in record.get("authors") or metadata.get("authors")]
    return [rows[k] for k in sorted(rows)], []


# --- v6.0 Phase 9: paper, full-text and slide sources ------------------------------------

LICENSE_STATEMENT = "as stated at the source"
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")


def _safe_name(value: str) -> str:
    """One path component: ASCII letters, digits, ``.``, ``_`` and ``-``; never empty, ``.`` or
    ``..``, which would leave the family's folder (review phase-9a2-r2 F4)."""
    name = _SAFE_NAME.sub("_", value.replace(":", "_"))
    return f"_{name}" if name in ("", ".", "..") else name


def link_or_copy(source: Path, dest: Path) -> None:
    """Hard-links ``source`` at ``dest``, copying only across volumes (v6.0 Phase 9, 3.3b).

    A destination that already exists is refused, never written over: on a case-insensitive
    disk a second name can be the first file, and writing it would write through the hard link
    into the workspace original (review phase-9a2-r2 F1).
    """
    if os.path.lexists(dest):
        raise FileExistsError(f"destination exists: {dest}")
    try:
        os.link(source, dest)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copyfile(source, dest)
        shutil.copystat(source, dest)


def _source_records(name: str, payload: Mapping[str, Any], spec: Mapping[str, Any],
                    links: Stage6Links = NO_LINKS) -> dict[str, list[Mapping[str, Any]]]:
    """The inventory records with a source file, per catalog paper id, by the same identity
    rules the catalog rows use, so a file is published only for a paper the catalog lists."""
    out: dict[str, list[Mapping[str, Any]]] = {}
    records = payload.get("artifact_records") if isinstance(payload, Mapping) else None
    if not isinstance(records, list):
        return out
    for record in records:
        if not isinstance(record, dict) or not record.get("source_path"):
            continue
        if name == "corpus_inventory":
            if not record.get("paper_key") or _reason(record.get("index_exclusion")) is not None or record.get("kept_copy") is False:
                continue
            key = str(record["paper_key"])
        elif name == "stage6_inventory":
            if record.get("source_family_id") not in PAPER_FAMILIES or _reason(record.get("index_exclusion")) is not None:
                continue
            families = spec.get("families")
            if families is not None and record["source_family_id"] not in families:
                continue
            identity = _stage6_identity(record, links)
            if identity is None:
                continue
            key = identity[0]
        else:
            continue
        out.setdefault(key, []).append(record)
    return out


def _source_within(workspace: Path, path: Path) -> None:
    """A source is read, never written: it must be named inside the workspace (no ``..``).
    Links are followed, since some workspaces keep their storage behind Drive links."""
    root = Path(os_path.abspath(workspace))
    full = Path(os_path.abspath(path))
    if not full.is_relative_to(root):
        raise ReaderFamiliesError("paper_source_outside_workspace", str(path))


_SHA256 = re.compile(r"[0-9a-f]{64}")


def _verified(workspace: Path, rel: str, sha256: Any) -> Path | None:
    """The source file if it is on disk and the inventory recorded its sha256; refuses one
    whose bytes differ from that record. A source with no valid recorded digest is not
    redistributed (review phase-9a2-r1 F4): nothing then says its bytes are the recorded ones."""
    path = workspace / rel
    _source_within(workspace, path)
    if not (isinstance(sha256, str) and _SHA256.fullmatch(sha256)) or not path.is_file():
        return None
    if _sha256(path) != sha256:
        raise ReaderFamiliesError("paper_source_mismatch", rel)
    return path


def _first_verified(workspace: Path, records: Sequence[Mapping[str, Any]], path_key: str,
                    sha_key: str) -> tuple[Path, str] | None:
    """The first record whose file is on disk with its recorded digest (review phase-9a2-r1
    F6: an unavailable first copy does not hide an available one)."""
    for record in records:
        path = _verified(workspace, str(record[path_key]), record.get(sha_key))
        if path is not None:
            return path, str(record[sha_key])
    return None


def _claim(links: dict[str, Path], rel: str, path: Path, owner: str, owners: dict[str, str]) -> None:
    """Places one file; two items that would share a destination are refused, never
    overwritten (review phase-9a2-r1 F2)."""
    # Case-insensitive, as the disk may be (review phase-9a2-r2 F1); names are ASCII.
    key = rel.casefold()
    if key in owners:
        raise ReaderFamiliesError("paper_destination_collision", f"{rel}: {owners[key]} and {owner}")
    links[rel] = path
    owners[key] = owner


def _source_host(url: Any) -> str:
    host = urlparse(str(url or "")).hostname
    return host or "unknown"


def _openreview_pdf_keys(url: Any) -> list[tuple[str, str]]:
    """The keys a download URL of an OpenReview PDF is matched by: the URL itself, and the
    note id a ``/pdf?id=`` or ``/attachment?id=...&name=pdf`` URL carries. Only openreview.net
    and its subdomains qualify."""
    if not isinstance(url, str):
        return []
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not (host == "openreview.net" or host.endswith(".openreview.net")):
        return []
    query = parse_qs(parsed.query)
    note = query.get("id", [""])[0]
    if parsed.path == "/pdf" or parsed.path == "/attachment":
        return [("id", note)] if note and (parsed.path == "/pdf" or query.get("name") == ["pdf"]) else []
    # The whole URL, host aside (api2. serves the same file): path and query both distinguish
    # documents (review phase-9a2-r3 F3).
    keys = [("pdf", parsed._replace(scheme="https", netloc="openreview.net", fragment="").geturl())] \
        if parsed.path.startswith("/pdf/") else []
    return keys


def _accepted_source_records(accepted: Any, inventory: Any) -> dict[str, list[Mapping[str, Any]]]:
    """The inventory records with a source file, per accepted paper (v6.0 Phase 9).

    The accepted-papers file names no file, so a record is a paper's source when its download
    URL is the paper's ``pdf_url`` (ICLR 2026) or names its id (``/attachment?id=...&name=pdf``,
    ICML 2026, or ``/pdf?id=``). An
    excluded record and a URL off openreview.net never match.
    """
    papers = accepted.get("papers") if isinstance(accepted, dict) else accepted
    records = inventory.get("artifact_records") if isinstance(inventory, Mapping) else None
    if not isinstance(papers, list) or not isinstance(records, list):
        return {}
    by_key: dict[tuple[str, str], str] = {}
    for paper in papers:
        if isinstance(paper, dict) and paper.get("id"):
            key = f"openreview:{paper['id']}"
            by_key.setdefault(("id", str(paper["id"])), key)
            for found in _openreview_pdf_keys(paper.get("pdf_url")):
                by_key.setdefault(found, key)
    out: dict[str, list[Mapping[str, Any]]] = {}
    for record in records:
        if not isinstance(record, dict) or not record.get("source_path") or _reason(record.get("index_exclusion")) is not None:
            continue
        provenance = record.get("provenance") if isinstance(record.get("provenance"), dict) else {}
        download = provenance.get("download_artifact") if isinstance(provenance.get("download_artifact"), dict) else {}
        matched = next((by_key[k] for url in (download.get("final_url"), download.get("source_url"))
                        for k in _openreview_pdf_keys(url) if k in by_key), None)
        if matched is not None:
            out.setdefault(matched, []).append(record)
    return out


def _paper_source_families(workspace: Path, spec: Mapping[str, Any], rows: Sequence[Mapping[str, Any]],
                           sources: Mapping[str, list[Mapping[str, Any]]], inventory: Any = None,
                           ) -> tuple[dict[str, str], dict[str, Path], int]:
    """Index files (text) and hard links (rel -> source) for the papers, texts and slides."""
    files: dict[str, str] = {}
    links: dict[str, Path] = {}
    owners: dict[str, str] = {}
    missing = 0
    paper_rows: list[dict[str, Any]] = []
    text_rows: list[dict[str, Any]] = []
    slide_rows: list[dict[str, Any]] = []
    for row in rows:
        pid = row["paper_id"]
        safe = _safe_name(pid)
        track = _safe_name(row.get("track") or "unknown")
        label = {
            "paper_id": pid,
            "title": row.get("title"),
            "authors": row.get("authors") or [],
            "official_url": row.get("official_url"),
            "source_host": _source_host(row.get("official_url")),
            "license": LICENSE_STATEMENT,
        }
        records = sources.get(pid, [])
        is_pdf = [r for r in records if str(r["source_path"]).lower().endswith(".pdf")]
        papers = [r for r in is_pdf if r.get("material_type") in (None, "paper")]
        slides = [r for r in is_pdf if r.get("material_type") == "slides"]
        if spec.get("pdfs") and papers:
            found = _first_verified(workspace, papers, "source_path", "source_sha256")
            if found is None:
                missing += 1
            else:
                rel = f"papers/{track}/{safe}.pdf"
                _claim(links, rel, found[0], pid, owners)
                paper_rows.append({**label, "file": rel, "sha256": found[1]})
        if spec.get("texts"):
            # A paper's full text only: slide OCR is never published as one (review phase-9a2-r1 F1).
            texted = [r for r in records if r.get("text_path") and r.get("material_type") in (None, "paper")]
            found = _first_verified(workspace, texted, "text_path", "text_sha256")
            if found is not None:
                rel = f"papers-text/{track}/{safe}.txt"
                _claim(links, rel, found[0], pid, owners)
                text_rows.append({**label, "file": rel, "sha256": found[1]})
        if spec.get("pdfs"):
            seen: set[str] = set()
            for record in slides:
                path = _verified(workspace, str(record["source_path"]), record.get("source_sha256"))
                digest = str(record.get("source_sha256"))
                if path is None or digest in seen:
                    continue
                seen.add(digest)
                rel = f"slides/papers/{safe}/slides-{len(seen)}.pdf"
                _claim(links, rel, path, pid, owners)
                slide_rows.append({**label, "kind": "paper_slides", "file": rel, "sha256": digest})
    talk_rows, talk_missing = _talk_slide_images(workspace, spec, inventory, links, owners)
    slide_rows.extend(talk_rows)
    missing += talk_missing
    takedown = str(spec.get("takedown") or "the maintainer's contact in this release's README")
    notice = ("Redistributed with attribution. These files are the work of their authors (named per item in "
              "index.jsonl, with the official page); nothing here is presented as this project's work. License: "
              f"{LICENSE_STATEMENT}. To ask for an item's removal, write to {takedown}.\n")
    for folder, items in (("papers", paper_rows), ("papers-text", text_rows), ("slides", slide_rows)):
        if items:
            files[f"{folder}/index.jsonl"] = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in items)
            files[f"{folder}/README.md"] = f"# {folder}\n\n{notice}"
    return files, links, missing


def _talk_slide_images(workspace: Path, spec: Mapping[str, Any], inventory: Any, links: dict[str, Path],
                       owners: dict[str, str]) -> tuple[list[dict[str, Any]], int]:
    """Slide images of the talks the inventory records (review phase-9a2-r1 F3).

    Only an inventory ``media_asset`` record of a kind ``talk_slide_images.media_kinds`` names,
    with a talk id (``metadata.item_id``) and a recorded sha256, is published, under
    ``slides/talks/<talk>/<slide index>.<ext>``; each talk's index row names its official page.
    """
    images = spec.get("talk_slide_images")
    kinds = images.get("media_kinds") if isinstance(images, Mapping) else None
    records = inventory.get("artifact_records") if isinstance(inventory, Mapping) else None
    if not kinds or not isinstance(records, list):
        return [], 0
    by_talk: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for record in records:
        if not isinstance(record, dict) or record.get("source_family_id") != "media_asset" or not record.get("source_path"):
            continue
        meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        talk = meta.get("item_id") or meta.get("talk_id")
        if meta.get("media_kind") not in kinds or not talk or _reason(record.get("index_exclusion")) is not None:
            continue
        index = meta.get("slide_index")
        if not isinstance(index, int) or isinstance(index, bool):
            continue
        if _talk_page(meta) is None:  # no official page, no publication (review phase-9a2-r2 F3)
            continue
        by_talk.setdefault(str(talk), []).append((index, record))
    rows: list[dict[str, Any]] = []
    missing = 0
    for talk, items in sorted(by_talk.items()):
        meta = items[0][1]["metadata"]
        digests: dict[str, str] = {}
        for index, record in sorted(items, key=lambda item: (item[0], str(item[1]["source_path"]))):
            path = _verified(workspace, str(record["source_path"]), _sha256_of(record))
            if path is None:
                missing += 1
                continue
            name = f"{index:04d}{Path(str(record['source_path'])).suffix.lower()}"
            rel = f"slides/talks/{_safe_name(talk)}/{name}"
            _claim(links, rel, path, f"talk {talk} slide {index}", owners)
            digests[name] = _sha256_of(record)
        if digests:
            page = _talk_page(meta)
            # Attribution from any of the talk's records, not only the first (review phase-9a2-r3 F2).
            metas = [item[1]["metadata"] for item in items]
            meta = {key: next((m[key] for m in metas if m.get(key)), None)
                    for key in ("speakers", "authors", "title", "item_title", "talk_title", "workshop_title", "item_kind")}
            speakers = meta.get("speakers") or meta.get("authors")
            rows.append({"kind": "talk_slide_images", "talk_id": talk, "item_kind": meta.get("item_kind"),
                         "title": meta.get("title") or meta.get("item_title") or meta.get("talk_title"),
                         "event": meta.get("workshop_title"),
                         "speakers": [str(name) for name in speakers] if isinstance(speakers, list) else [],
                         "official_url": page, "source_host": _source_host(page), "files": len(digests),
                         "license": LICENSE_STATEMENT, "file_sha256": digests})
    return rows, missing


_SLIDESLIVE_ID = re.compile(r"[0-9]{5,12}")


def _talk_page(meta: Mapping[str, Any]) -> str | None:
    """A talk's official page: its event page, else its SlidesLive page (ICLR 2026 records name
    the SlidesLive id only). The page names the speakers when the record does not."""
    page = meta.get("item_page_url")
    if isinstance(page, str):
        parsed = urlparse(page.strip())
        if parsed.scheme.lower() == "https" and parsed.hostname:  # HTTPS:// too (review phase-9a2-r3 F4)
            return parsed._replace(scheme="https").geturl()
    slideslive = str(meta.get("slideslive_id") or "")
    return f"https://slideslive.com/{slideslive}" if _SLIDESLIVE_ID.fullmatch(slideslive) else None


def _tree_pdfs(workspace: Path, tree: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """The PDFs of one copied folder, by file stem, once the folder's digest matches the
    ``tree_sha256`` its copy receipt recorded (``scripts/copy_late_paper_sets.py``: one row
    ``<path under the destination>\\0<sha256>\\0<size>`` per file, in sorted order).

    ICLR 2025 and NeurIPS 2025 hold their PDFs this way: the inventory records the texts, and
    the receipt the folder of PDFs. A folder that differs from its receipt is refused; a stem
    two files share names no paper, and is returned apart.
    """
    receipt_path = workspace / str(tree.get("receipt") or "")
    _source_within(workspace, receipt_path)
    receipt = _read_json(receipt_path, "pdf_tree_receipt")
    folder = str(tree.get("path") or "")
    entry = next((e for e in receipt.get("copy") or [] if isinstance(e, dict) and e.get("path") == folder), None)
    destination = workspace / str(receipt.get("destination") or "")
    root = destination / folder
    _source_within(workspace, root)
    if entry is None or not isinstance(entry.get("tree_sha256"), str) or not root.is_dir():
        raise ReaderFamiliesError("pdf_tree_unrecorded", folder)
    rows: list[str] = []
    found: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(destination).as_posix()
        digest = _sha256(path)
        rows.append(f"{relative}\0{digest}\0{path.stat().st_size}")
        if path.suffix.lower() == ".pdf":
            found.setdefault(path.stem, []).append({
                "source_path": path.relative_to(workspace).as_posix(), "source_sha256": digest, "material_type": "paper"})
    if hashlib.sha256(("\n".join(rows) + "\n").encode("utf-8")).hexdigest() != entry["tree_sha256"]:
        raise ReaderFamiliesError("paper_source_mismatch", f"{folder} (tree_sha256 differs from its copy receipt)")
    shared = {stem for stem, items in found.items() if len(items) > 1}
    return {stem: items[0] for stem, items in found.items() if stem not in shared}, shared


def _apply_link_corrections(workspace: Path, rel: str, rows: Sequence[dict[str, Any]]) -> None:
    """Replaces or clears the official link of named catalog papers (v6.0 Phase 9).

    A committed, operator-owned file: ``{"corrections": {paper_id: {"official_url": https URL
    or null, "reason": text}}}``. Used where the source stopped serving a page the downloads
    recorded (CVPR 2026: 28 papers CVF no longer lists). Every correction must name a catalog
    paper, give a reason, and an https URL or null; anything else is refused.
    """
    path = workspace / rel
    _source_within(workspace, path)
    payload = _read_json(path, "link_corrections")
    corrections = payload.get("corrections") if isinstance(payload, Mapping) else None
    if not isinstance(corrections, Mapping):
        raise ReaderFamiliesError("link_correction_invalid", "corrections")
    by_id = {row["paper_id"]: row for row in rows}
    for pid, fix in corrections.items():
        url = fix.get("official_url", "missing") if isinstance(fix, Mapping) else "missing"
        reason = fix.get("reason") if isinstance(fix, Mapping) else None
        if pid not in by_id or not (isinstance(reason, str) and reason.strip()) or not (
                url is None or (isinstance(url, str) and urlparse(url).scheme == "https" and urlparse(url).hostname)):
            raise ReaderFamiliesError("link_correction_invalid", str(pid))
        by_id[pid]["official_url"] = url


def _paper_inventory(workspace: Path, spec: Any) -> Any:
    """The corpus inventory ``paper_sources.inventory`` names, or None."""
    if not (isinstance(spec, Mapping) and spec.get("inventory")):
        return None
    return _read_json(workspace / str(spec["inventory"]), "paper_sources_inventory")


def _sha256_of(record: Mapping[str, Any]) -> str:
    meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    return str(record.get("source_sha256") or meta.get("sha256"))


CATALOG_ADAPTERS = {
    "corpus_inventory": _rows_from_inventory,
    "openreview_accepted_papers": _rows_from_accepted_papers,
    "stage6_inventory": _rows_from_stage6_inventory,
}


def _topic_papers(workspace: Path, spec: Mapping[str, Any], rows: list[dict[str, Any]]) -> tuple[dict[str, list[str]], int]:
    folder = spec.get("validation")
    if not folder or not (workspace / folder).is_dir():
        return {}, 0
    by_bare = {row["paper_id"].partition(":")[2]: row["paper_id"] for row in rows}
    topics: dict[str, list[str]] = {}
    unresolved = 0
    for path in sorted((workspace / folder).glob("*.json")):
        payload = _read_json(path, "topic_validation")
        ids: list[str] = []
        for ref in payload.get("valid_reference_ids") or []:
            bare = str(ref).partition(":")[2]
            if bare in by_bare and by_bare[bare] not in ids:
                ids.append(by_bare[bare])
            else:
                unresolved += 1
        topics[path.stem] = sorted(ids)
    return topics, unresolved


# --- statistics ---------------------------------------------------------------------


def _talks_with_display(talks: Mapping[str, Any]) -> dict[str, Any]:
    by_kind = {
        kind: {"display": talk_display_name(kind), **{k: int(v.get(k, 0)) for k in ("listed", "admitted", "excluded")}}
        for kind, v in sorted((talks.get("by_kind") or {}).items())
    }
    for kind, row in by_kind.items():
        if row["listed"] != row["admitted"] + row["excluded"]:
            raise ReaderFamiliesError("talks_do_not_balance", kind)
    return {"listed": int(talks.get("listed", 0)), "admitted": int(talks.get("admitted", 0)),
            "excluded": dict(sorted((talks.get("excluded") or {}).items())), "by_kind": by_kind}


def _statistics_from_inventory(workspace: Path, rel: str) -> dict[str, Any]:
    path = workspace / rel
    payload = _read_json(path, "statistics_inventory")
    by_track: dict[str, int] = {}
    talks: dict[str, dict[str, int]] = {}
    excluded: dict[str, int] = {}
    for record in payload.get("artifact_records") or []:
        if not isinstance(record, dict):
            continue
        family = record.get("source_family_id")
        reason = _reason(record.get("index_exclusion"))
        if family in PAPER_FAMILIES and reason is None and record.get("kept_copy") is not False:
            track = PAPER_FAMILIES[family]
            by_track[track] = by_track.get(track, 0) + 1
        elif family == SPEECH_FAMILY:
            row = talks.setdefault(str(record.get("item_kind") or "unspecified"), {"listed": 0, "admitted": 0, "excluded": 0})
            row["listed"] += 1
            if reason is None and record.get("index_exclusion") is None:
                row["admitted"] += 1
            else:
                row["excluded"] += 1
                excluded[reason or "unspecified"] = excluded.get(reason or "unspecified", 0) + 1
    sha = _sha256(path)
    return {
        "papers": {"total": sum(by_track.values()), "by_track": dict(sorted(by_track.items()))},
        "corpus_version": {"label": f"{workspace.name}-inventory-{sha[:12]}", "inventory_sha256": sha},
        "talks": {"listed": sum(r["listed"] for r in talks.values()), "admitted": sum(r["admitted"] for r in talks.values()),
                  "excluded": excluded, "by_kind": talks},
    }


def _statistics(workspace: Path, sources: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """The release statistics and which source they came from (``file`` or ``inventory``)."""
    spec = sources.get("statistics") or {}
    if spec.get("path") and (workspace / spec["path"]).is_file():
        raw, used = _read_json(workspace / spec["path"], "statistics"), "file"
    elif spec.get("inventory"):
        raw, used = _statistics_from_inventory(workspace, spec["inventory"]), "inventory"
    else:
        return None, None
    stats: dict[str, Any] = {"papers": raw.get("papers"), "corpus_version": raw.get("corpus_version")}
    if raw.get("talks"):
        stats["talks"] = _talks_with_display(raw["talks"])
    if raw.get("previous_corpus"):
        stats["previous_corpus"] = raw["previous_corpus"]
    if sources.get("d11_note"):
        stats["d11_note"] = str(sources["d11_note"])
    return stats, used


# --- limitations --------------------------------------------------------------------


def _limitations_source(workspace: Path, sources: Mapping[str, Any]) -> dict[str, Any] | None:
    spec = sources.get("limitations") or {}
    if not spec.get("path"):
        return None
    return _read_json(workspace / spec["path"], "limitations_source")


def _close_lines(project_root: Path, source: Mapping[str, Any]) -> list[str]:
    rel = str(source.get("close_record") or "")
    path = (project_root / rel).resolve()
    if not rel or not path.is_relative_to(project_root.resolve()) or not path.is_file():
        raise ReaderFamiliesError("close_record_missing", rel)
    return path.read_text(encoding="utf-8").splitlines()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _redact(text: str, tokens: list[str]) -> str:
    for token in sorted(tokens, key=len, reverse=True):
        text = text.replace(token, "<redacted:name>")
    return redact_publishing_markers(text)


def build_limitations(project_root: Path, source: Mapping[str, Any], *, bundle_id: str, source_sha256: str) -> dict[str, Any]:
    """The public limitations record; every quote must sit at the lines it cites."""
    lines = _close_lines(project_root, source)
    items = []
    for item in source.get("items") or []:
        start, end = (int(x) for x in item.get("close_record_lines") or (0, 0))
        cited = _norm(" ".join(lines[start - 1:end])) if 1 <= start <= end <= len(lines) else ""
        quote = _norm(str(item.get("quote") or ""))
        if not quote or not cited or quote not in cited:
            raise ReaderFamiliesError("quote_not_at_lines", str(item.get("id")))
        tokens = [str(t) for t in item.get("redact") or []]
        items.append({
            "id": str(item["id"]),
            "kind": str(item.get("kind") or ""),
            "summary": _redact(str(item.get("summary") or ""), tokens),
            "quote": _redact(str(item["quote"]), tokens),
            "close_record_lines": [start, end],
            "artifacts": [str(a) for a in item.get("artifacts") or []],
        })
    close_path = project_root / str(source["close_record"])
    return {
        "bundle_id": bundle_id,
        "close_record": str(source["close_record"]),
        "close_record_sha256": _sha256(close_path),
        "source_sha256": source_sha256,
        "items": items,
    }


def limitations_markdown(record: Mapping[str, Any]) -> str:
    out = ["# Limitations", "", f"Release `{record['bundle_id']}`. Each item comes from the conference's close record.", ""]
    for item in record["items"]:
        out.append(f"- **{item['kind']}** ({item['id']}): {item['summary']}")
    return "\n".join(out) + "\n"


def check_limitations(workspace: Path, *, project_root: Path, bundle_id: str | None = None) -> tuple[int, dict[str, Any]]:
    """Row by row: every accepted line range of the close record is covered by an item.

    Exit 0 when every range is covered; 1 when one is not (named in ``uncovered``); 2 when the
    source or the close record cannot be read or a quote is not at its lines.
    """
    try:
        sources = _read_json(workspace / SOURCES_PATH, "reader_sources")
        source = _limitations_source(workspace, sources)
        if source is None:
            raise ReaderFamiliesError("limitations_source_missing")
        build_limitations(project_root, source, bundle_id="check", source_sha256="")
    except ReaderFamiliesError as exc:
        return 2, {"error": str(exc)}
    covered = [tuple(int(x) for x in item["close_record_lines"]) for item in source.get("items") or []]
    uncovered = [
        [int(a), int(b)] for a, b in source.get("accepted_lines") or []
        if not any(s <= int(a) and int(b) <= e for s, e in covered)
    ]
    report: dict[str, Any] = {"uncovered": uncovered, "items": len(covered)}
    failed = bool(uncovered)
    if bundle_id is not None:
        # The produced record must hold every source item (review phase-6a-r1 F7).
        record_path = workspace / STAGING_DIR / bundle_id / "limitations" / "limitations.json"
        if not SAFE_BUNDLE_ID.fullmatch(bundle_id) or not record_path.is_file():
            report["record"] = "missing"
            return 1, report
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            report["record"] = "invalid"
            return 1, report
        spec_path = workspace / sources["limitations"]["path"]
        expected_record = build_limitations(project_root, source, bundle_id=bundle_id, source_sha256=_sha256(spec_path))
        # The whole record, metadata and item list included, must be what the source gives
        # (review phase-6a-r3 F3): a duplicate, an extra or a non-object item all differ.
        report["record_matches_source"] = record == expected_record
        failed = failed or not report["record_matches_source"]
        produced = {str(item.get("id")): item for item in record.get("items") or [] if isinstance(item, dict)}
        expected = expected_record["items"]
        missing = sorted(str(item["id"]) for item in expected if str(item["id"]) not in produced)
        # Each produced item must equal what the source gives, redaction included (r2 F3).
        differing = sorted(str(item["id"]) for item in expected
                           if str(item["id"]) in produced and produced[str(item["id"])] != item)
        extra = sorted(set(produced) - {str(item["id"]) for item in expected})
        report.update({"record": "present", "missing_items": missing, "differing_items": differing, "extra_items": extra})
        failed = failed or bool(missing or differing or extra)
    return (1 if failed else 0), report


# --- the build ----------------------------------------------------------------------


def _narratives(workspace: Path, sources: Mapping[str, Any]) -> dict[str, str]:
    spec = sources.get("narratives") or {}
    folder = workspace / str(spec.get("dir") or "analysis")
    pattern = str(spec.get("pattern") or "[0-9][0-9]_*.md")
    if not folder.is_dir():
        return {}
    return {
        f"narratives/{path.name}": redact_publishing_markers(path.read_text(encoding="utf-8"))
        for path in sorted(folder.iterdir())
        if path.is_file() and fnmatch.fnmatch(path.name, pattern)
    }


SAFE_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
TRANSCRIPT_NOTICE = (
    "Transcript of the talk's recording ({source}), made by speech recognition or taken from the "
    "host's captions. It may contain errors. The words are the speakers'; listen to the recording "
    "on the talk's page before quoting it."
)


def _workspace_file(workspace: Path, rel: str) -> Path:
    """A workspace file, refused unless it lies inside the workspace and is reached through no
    link (its real path is its lexical path)."""
    root = Path(os_path.abspath(workspace))
    full = Path(os_path.normpath(root / rel))
    if not full.is_relative_to(root):
        raise ReaderFamiliesError("transcript_path_unsafe", rel)
    if Path(os_path.realpath(full)) != Path(os_path.realpath(root)) / full.relative_to(root):
        raise ReaderFamiliesError("transcript_path_unsafe", rel)
    if not full.is_file():
        raise ReaderFamiliesError("transcript_text_missing", rel)
    return full


def _plain_transcript(text: str) -> str:
    """Readable text from whatever Stage 6 indexes: a JSON transcript's ``text``; else its
    segments joined, with a heading where an annotated recording moves to the next talk;
    else the text itself."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return text.strip()
    if not isinstance(payload, Mapping):
        return text.strip()
    if isinstance(payload.get("text"), str) and payload["text"].strip():
        return payload["text"].strip()
    blocks: list[tuple[str | None, list[str]]] = []
    for segment in payload.get("segments") or []:
        if not isinstance(segment, Mapping) or not str(segment.get("text") or "").strip():
            continue
        heading = None
        if segment.get("talk_title"):
            speaker = str(segment.get("talk_speaker") or "").strip()
            if speaker.lower() == "unknown":
                speaker = ""
            heading = str(segment["talk_title"]).strip() + (f" ({speaker})" if speaker else "")
        if not blocks or blocks[-1][0] != heading:
            blocks.append((heading, []))
        blocks[-1][1].append(" ".join(str(segment["text"]).split()))
    return "\n\n".join((f"## {h}\n\n" if h else "") + " ".join(words) for h, words in blocks).strip()


EVENT_ITEM = re.compile(r"event:([a-z][a-z_-]*[a-z])-([0-9]+)")
MEDIA_ASSET_ITEM = re.compile(r"media_asset/([A-Za-z0-9][A-Za-z0-9._-]*)/")
OPENREVIEW_GROUP = "https://openreview.net/group?id={}"


def _talk_pages(workspace: Path, rel: str | None) -> dict[str, Mapping[str, Any]]:
    """Talk pages by item id from a SlidesLive media-recovery receipt's ``page_assets``
    (``item_id``, ``kind``, ``page_url``), for transcript records that name only their
    recording (ICLR 2026, 6b)."""
    if not rel:
        return {}
    payload = _read_json(workspace / rel, "talk_pages")
    assets = payload.get("page_assets") if isinstance(payload, Mapping) else None
    return {str(a["item_id"]): a for a in assets or [] if isinstance(a, Mapping) and a.get("item_id")}


def _transcript_identity(record: Mapping[str, Any], talk_pages: Mapping[str, Mapping[str, Any]] | None = None,
                         ) -> tuple[str, str, str, str]:
    """``(item id, title, kind, page)``: an ICML/NeurIPS-style ``item_id``, else ``video-<id>``;
    else a workshop recording named by its workshop, else the item its recording was
    downloaded for, found in ``talk_pages`` (ICLR 2026)."""
    meta = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
    item = str(record.get("item_id") or meta.get("item_id") or "")
    event = EVENT_ITEM.fullmatch(str(record.get("video_id") or ""))
    if not item and event and not (meta.get("title") or record.get("title")):
        # An untitled session recording of one event (event:oral-31735, ICLR 2025): named by
        # its kind and number, as ICLR 2026's posters (owner ruling, 2026-11-18).
        raw, number = event.group(1), event.group(2)
        kind = talk_display_name(raw if raw in TALK_DISPLAY_NAMES else "unspecified")
        pages = [record.get("item_page_url"), meta.get("item_page_url"), *(record.get("source_event_urls") or [])]
        page = next((p for p in pages if isinstance(p, str) and p.startswith("https://")), "")
        return f"{raw}-{number}", f"{kind} {number}", kind, page
    if not item and record.get("video_id"):
        # A video id may carry a namespace (``event:115787``): anything that cannot sit in a
        # file name becomes "-" (6b, NeurIPS 2025).
        item = "video-" + re.sub(r"[^A-Za-z0-9._-]", "-", str(record["video_id"]))
    if not item and meta.get("workshop_id") and meta.get("talk_id"):
        # A whole workshop recording, split into its talks by headings in the text.
        workshop = str(meta["workshop_id"])
        short = re.sub(r"[^A-Za-z0-9._-]", "-", workshop.rstrip("/").rsplit("/", 1)[-1])
        item = f"workshop-{short}-" + re.sub(r"[^A-Za-z0-9._-]", "-", str(meta["talk_id"]))
        title = " ".join(str(meta.get("workshop_title") or item).split())
        page = OPENREVIEW_GROUP.format(workshop) if re.fullmatch(r"[A-Za-z0-9._/-]+", workshop) else ""
        return item, title, talk_display_name("workshop"), page
    if not item and talk_pages:
        found = MEDIA_ASSET_ITEM.search(str(record.get("source_path") or ""))
        asset = talk_pages.get(found.group(1)) if found else None
        if asset is not None:
            item = str(asset["item_id"])
            raw = str(asset.get("kind") or "")
            kind = talk_display_name(raw if raw in TALK_DISPLAY_NAMES else "unspecified")
            url = str(asset.get("page_url") or "")
            number = item.rsplit("-", 1)[-1]
            return item, f"{kind} {number}", kind, url if url.startswith("https://") else ""
    title = " ".join(str(meta.get("title") or record.get("title") or item).split())
    pages = [record.get("item_page_url"), meta.get("item_page_url"), *(record.get("source_event_urls") or [])]
    page = next((p for p in pages if isinstance(p, str) and p.startswith("https://")), "")
    raw = str(record.get("item_kind") or meta.get("item_kind") or record.get("event_route_family") or "")
    if not raw and page:
        # A record with no kind takes it from its official page's path (.../poster/39435), and
        # only a known kind name counts (owner ruling, CVPR 2026, 2026-11-18).
        raw = next((seg for seg in urlparse(page).path.split("/") if seg in TALK_DISPLAY_NAMES and seg != "unspecified"), "")
    return item, title, talk_display_name(raw or "unspecified"), page


def _recording_identity(record: Mapping[str, Any], item: str) -> str:
    """The id a record names its recording by, before it is made a file name."""
    meta = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
    for value in (record.get("item_id"), meta.get("item_id"), record.get("video_id")):
        if value:
            return str(value)
    if meta.get("workshop_id") and meta.get("talk_id"):
        return f"{meta['workshop_id']}#{meta['talk_id']}"
    return item


def _transcripts(workspace: Path, spec: Mapping[str, Any]) -> dict[str, str]:
    """Each admitted talk transcript as ``transcripts/<item_id>.md`` with a header, and
    ``transcripts/index.jsonl`` (owner ruling D23, 6b). The text is the one Stage 6 indexes
    (``read_indexable_source_text``), made plain. Records without indexable text (a
    recording with no speech) are left out; a record whose id is not a plain name, or whose
    text is missing or outside the workspace, refuses the build."""
    from conference_pipeline.indexing.corpus_vector_store import read_indexable_source_text, select_indexable_text_source

    payload = _read_json(workspace / str(spec.get("inventory") or ""), "transcript_inventory")
    records = payload.get("artifact_records") if isinstance(payload, Mapping) else None
    talk_pages = _talk_pages(workspace, spec.get("talk_pages"))
    files: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for record in records or []:
        if not isinstance(record, Mapping) or record.get("source_family_id") != "speech_transcript":
            continue
        if not record.get("indexable_text") or _reason(record.get("index_exclusion")) is not None:
            continue
        item, title, kind, page = _transcript_identity(record, talk_pages)
        if not SAFE_ITEM_ID.fullmatch(item) or ".." in item:
            raise ReaderFamiliesError("transcript_id_unsafe", item)
        rel = f"transcripts/{item}.md"
        source = _recording_identity(record, item)
        if seen.setdefault(item, source) != source:
            # Two recordings whose ids become one name (talk:a, talk-a): which one the release
            # shows would depend on order (review phase-6b-r1 F5).
            raise ReaderFamiliesError("transcript_id_collision", f"{item}: {seen[item]} and {source}")
        if rel in files:
            continue
        path, _, error = select_indexable_text_source(workspace, dict(record))
        if path is None:
            raise ReaderFamiliesError("transcript_text_missing", str(record.get("artifact_id") or error))
        _workspace_file(workspace, os_path.relpath(os_path.abspath(path), os_path.abspath(workspace)))
        text, _, _ = read_indexable_source_text(workspace, dict(record))
        text = redact_publishing_markers(_plain_transcript(text))
        meta = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
        source = str(meta.get("provider_model") or record.get("transcript_source") or "speech recognition")
        lines = [f"# {title}", "", f"- Kind: {kind}"]
        if page:
            lines.append(f"- Talk page and recording: {page}")
        lines += ["", f"> {TRANSCRIPT_NOTICE.format(source=source)}", "", text, ""]
        files[rel] = redact_publishing_markers("\n".join(lines))
        rows.append({"item_id": item, "kind": kind, "title": title, "page_url": page or None,
                     "transcript": rel, "model": source})
    files["transcripts/index.jsonl"] = "".join(
        json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in sorted(rows, key=lambda r: r["item_id"]))
    return files


def _presentations(workspace: Path, spec: Mapping[str, Any]) -> dict[str, Any]:
    """A release presentation manifest built from the decks themselves (owner ruling D22, 6b).

    The workspace's own ``presentation_manifest.json`` is a stage snapshot that can name only
    some decks (ICML 2026's named 3 of 14). This lists every deck folder holding a deck HTML
    matched by ``html``, titled from its ``presentation_frame.json`` (``audience_title``),
    else its id. Folders matched by ``executive`` are executive summaries; the rest are
    topic deep dives."""
    decks = workspace / str(spec.get("decks") or "decks")
    html = str(spec.get("html") or "*/presentation.html")
    executive = str(spec.get("executive") or "executive_*")
    entries = []
    for folder in sorted(p for p in decks.iterdir() if p.is_dir() and not p.is_symlink()) if decks.is_dir() else []:
        if not any(fnmatch.fnmatch(f"{folder.name}/{child.name}", html) for child in folder.iterdir() if child.is_file()):
            continue
        title = folder.name
        frame = folder / "presentation_frame.json"
        if frame.is_file():
            data = _read_json(frame, "presentation_frame")
            if isinstance(data, Mapping) and str(data.get("audience_title") or "").strip():
                title = str(data["audience_title"]).strip()
        heading = workspace / str(spec.get("title_markdown") or "").replace("{id}", folder.name)
        if title == folder.name and spec.get("title_markdown") and heading.is_file():
            # A deck with no frame (NeurIPS 2025) takes its topic's first Markdown heading.
            first = next((ln for ln in heading.read_text(encoding="utf-8").splitlines() if ln.startswith("# ")), "")
            title = first[2:].strip() or title
        kind = "executive-summary" if fnmatch.fnmatch(folder.name, executive) else "topic-deep-dive"
        entries.append({"id": folder.name, "presentation_type": kind, "title": title})
    return {"schema_version": 1, "generator": "conference_pipeline.publishing.reader_families", "presentations": entries}


def _confine(workspace: Path, target: Path) -> None:
    """The destination is deleted and rewritten, so it must lie strictly under the workspace's
    own ``storage/release-staging``, reached through real folders only: no component from the
    workspace down to it may be a link (review phase-6a-r1 F1, r2 F1, r3 F1)."""
    root = Path(os_path.abspath(workspace))
    full = Path(os_path.abspath(target))
    staging = root / STAGING_DIR
    if full == staging or not full.is_relative_to(staging):
        raise ReaderFamiliesError("output_unsafe", target.as_posix())
    current = root
    for part in full.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise ReaderFamiliesError("output_through_link", current.relative_to(root).as_posix())


def build_reader_families(workspace: Path, *, bundle_id: str, project_root: Path, out: Path | None = None,
                          render_pdf: Any = None) -> ReaderFamiliesResult:
    """Write the reader families for ``bundle_id``; on any refusal nothing is written.

    ``render_pdf`` replaces the Playwright renderer of ``regenerated_pdfs`` (tests)."""
    workspace = Path(workspace)
    # The bundle id names the folder that is deleted and rewritten (review phase-6a-r1 F1).
    if not SAFE_BUNDLE_ID.fullmatch(bundle_id) or ".." in bundle_id:
        raise ReaderFamiliesError("bundle_id_unsafe", bundle_id)
    sources = _read_json(workspace / SOURCES_PATH, "reader_sources")
    files: dict[str, str] = {}

    # One catalog source, or a list merged in order: the first source wins on a paper id (6b:
    # ICML's main papers carry OpenReview ids only in the accepted-papers file).
    catalog = sources.get("catalog") or {}
    specs = catalog if isinstance(catalog, list) else [catalog]
    adapter = "none" if all(str(spec.get("adapter") or "none") == "none" for spec in specs) else "merged"
    rows: list[dict[str, Any]] = []
    excluded: list[str] = []
    unresolved = 0
    collected: dict[str, list[Mapping[str, Any]]] = {}
    paper_inventory = _paper_inventory(workspace, sources.get("paper_sources"))
    if adapter != "none":
        merged: dict[str, dict[str, Any]] = {}
        excluded_set: set[str] = set()
        for spec in specs:
            name = str(spec.get("adapter") or "none")
            if name == "none":
                continue
            if name not in CATALOG_ADAPTERS:
                raise ReaderFamiliesError("catalog_adapter_unknown", name)
            payload = _read_json(workspace / str(spec.get("path") or ""), "catalog_source")
            paper_sources = sources.get("paper_sources")
            if paper_sources:
                links6 = _stage6_links(workspace, spec) if name == "stage6_inventory" else NO_LINKS
                if name == "openreview_accepted_papers" and isinstance(paper_sources, Mapping) and paper_sources.get("inventory"):
                    found_by_key = _accepted_source_records(payload, paper_inventory)
                else:
                    found_by_key = _source_records(name, payload, spec, links6)
                for key, found in found_by_key.items():
                    # Every source's records, the first source's first: a missing first copy does
                    # not hide a later source's (review phase-9a2-r2 F2).
                    collected.setdefault(key, []).extend(found)
            if name == "stage6_inventory":
                got, gone = _rows_from_stage6_inventory(payload, spec.get("families"), _stage6_links(workspace, spec))
            elif name == "corpus_inventory" and spec.get("unit_links"):
                got, gone = _rows_from_inventory(payload, _unit_urls(workspace, payload))
            else:
                got, gone = CATALOG_ADAPTERS[name](payload)
            excluded_set.update(gone)
            for row in got:
                merged.setdefault(row["paper_id"], row)
        excluded = sorted(excluded_set)
        rows = [merged[key] for key in sorted(merged) if key not in excluded_set]
        if sources.get("link_corrections"):
            _apply_link_corrections(workspace, str(sources["link_corrections"]), rows)
        topics, unresolved = _topic_papers(workspace, sources.get("topics") or {}, rows)
        topics_by_paper: dict[str, list[str]] = {}
        for topic, ids in topics.items():
            for pid in ids:
                topics_by_paper.setdefault(pid, []).append(topic)
        for row in rows:
            row["topics"] = sorted(topics_by_paper.get(row["paper_id"], []))
            row["authors"] = _clean_authors(row.get("authors") or [])
            _validate_row(row)
        files["catalog/papers.jsonl"] = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows)
        files["catalog/topic_papers.json"] = _dump(topics)
        files["catalog/excluded_ids.json"] = _dump({"excluded": excluded})

    stats, stats_source = _statistics(workspace, sources)
    if stats is not None and adapter != "none" and stats_source == "inventory":
        # The published counts are the catalog's: a statistic that counted files or
        # unidentified records would contradict the catalog (review phase-6a-r1 F2).
        by_track: dict[str, int] = {}
        for row in rows:
            by_track[row["track"]] = by_track.get(row["track"], 0) + 1
        stats["papers"] = {"total": len(rows), "by_track": dict(sorted(by_track.items()))}
    if stats is not None:
        files["catalog/statistics.json"] = _dump(stats)

    files.update(_narratives(workspace, sources))

    source = _limitations_source(workspace, sources)
    if source is not None:
        spec_path = workspace / sources["limitations"]["path"]
        record = build_limitations(project_root, source, bundle_id=bundle_id, source_sha256=_sha256(spec_path))
        files["limitations/limitations.json"] = _dump(record)
        files["limitations/limitations.md"] = limitations_markdown(record)

    if sources.get("transcripts"):
        files.update(_transcripts(workspace, sources["transcripts"]))

    if sources.get("presentations"):
        files["presentations/presentation_manifest.json"] = _dump(_presentations(workspace, sources["presentations"]))

    # Deck PDFs rendered again from the published HTML (D8 a), under pdfs/<deck>/.
    binaries: dict[str, bytes] = {}
    excluded_pdfs: tuple[str, ...] = ()
    if sources.get("regenerated_pdfs"):
        try:
            regenerated = regenerate_deck_pdfs(workspace, sources["regenerated_pdfs"], render=render_pdf)
        except PdfRegenerationError as exc:
            raise ReaderFamiliesError(exc.code, exc.subject) from exc
        binaries = {f"pdfs/{rel}": data for rel, data in regenerated.files.items()}
        excluded_pdfs = regenerated.excluded

    links: dict[str, Path] = {}
    missing_sources = 0
    if sources.get("paper_sources"):
        tree_missing = 0
        for tree in (sources["paper_sources"].get("pdf_trees") or []) if isinstance(sources["paper_sources"], Mapping) else []:
            pdfs, shared = _tree_pdfs(workspace, tree)
            for row in rows:
                bare = row["paper_id"].partition(":")[2]
                if bare in pdfs:
                    collected.setdefault(row["paper_id"], []).append(pdfs[bare])
                elif bare in shared:
                    tree_missing += 1
        source_files, links, missing_sources = _paper_source_families(
            workspace, sources["paper_sources"], rows, collected, paper_inventory)
        missing_sources += tree_missing
        files.update(source_files)

    target = Path(out) if out is not None else workspace / STAGING_DIR / bundle_id
    _confine(workspace, target)
    if target.exists():
        shutil.rmtree(target)
    for rel, text in sorted(files.items()):
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for rel, data in sorted(binaries.items()):
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for rel, source in sorted(links.items()):
        # Hard links: the 190 GB of papers and slides take no extra space (v6.0 Phase 9 3.3b);
        # a copy only across volumes.
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        link_or_copy(source, path)
    return ReaderFamiliesResult(out=target, rows=len(rows), excluded=len(excluded),
                                unresolved_topic_references=unresolved,
                                files=tuple(sorted([*files, *binaries, *links])),
                                excluded_pdfs=excluded_pdfs, linked=len(links), missing_sources=missing_sources)
