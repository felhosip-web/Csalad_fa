"""GEDCOM 7 export and GEDCOM 5.5.1/7 import for family trees."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from typing import Any

from .models import PackageError, ParentChild, Person, PersonSourceLink, SourceRecord, UnionRecord
from .validators import ALLOWED_RELATION_TYPES, ALLOWED_SOURCE_TYPES, ALLOWED_UNION_STATUSES
from .version import BACKEND_VERSION

_MONTH_NUM_TO_GED = {
    1: "JAN",
    2: "FEB",
    3: "MAR",
    4: "APR",
    5: "MAY",
    6: "JUN",
    7: "JUL",
    8: "AUG",
    9: "SEP",
    10: "OCT",
    11: "NOV",
    12: "DEC",
}
_MONTH_GED_TO_NUM = {v: k for k, v in _MONTH_NUM_TO_GED.items()}

_GED_LINE_RE = re.compile(r"^(\d+)\s+(?:(@[^@\s]+@)\s+)?([A-Za-z0-9_]+)(?:\s(.*))?$")
_ISO_DATE_RE = re.compile(r"^(~?)(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")
_GEDCOM_POINTER_RE = re.compile(r"^@[^@\s]+@$")
_GEDCOM_RELATION_ALIASES = {"birth": "biological", "adopted": "adoptive"}


def _normalize_gedcom_relation(value: str, field: str) -> str:
    normalized = value.strip().lower()
    relation_type = _GEDCOM_RELATION_ALIASES.get(normalized, normalized)
    if relation_type not in ALLOWED_RELATION_TYPES:
        raise PackageError(
            f"A GEDCOM {field} mező érvénytelen gyermekkapcsolatot tartalmaz: {value!r}.",
            code="INVALID_GEDCOM_FAMILY",
        )
    return relation_type


def _parse_gedcom_pedi(node: _GedNode, field: str) -> str:
    value = node.value.strip()
    if value.upper() == "OTHER":
        phrases = _child_map(node).get("PHRASE", [])
        if len(phrases) != 1:
            raise PackageError(
                f"A GEDCOM {field} OTHER értékéhez pontosan egy PHRASE mező szükséges.",
                code="INVALID_GEDCOM_FAMILY",
            )
        return _normalize_gedcom_relation(phrases[0].value, field)
    return _normalize_gedcom_relation(value, field)


@dataclass
class _GedNode:
    level: int
    tag: str
    value: str
    xref: str | None = None
    escaped_value: bool = False
    children: list[_GedNode] = field(default_factory=list)


@dataclass
class ParsedGedcomData:
    tree_name: str
    persons: list[dict[str, Any]]
    unions: list[dict[str, Any]]
    relations: list[dict[str, Any]]
    unknown_parent_slots: list[dict[str, Any]]
    sources: list[dict[str, Any]]
    person_sources: list[dict[str, Any]]
    metadata: dict[str, dict[str, dict[str, Any]]]
    extra_records: list[dict[str, Any]]


def _format_gedcom_date(normalized: str) -> str:
    raw = (normalized or "").strip()
    if not raw:
        return ""
    match = _ISO_DATE_RE.match(raw)
    if not match:
        return raw
    approx = bool(match.group(1))
    year = int(match.group(2))
    month = int(match.group(3)) if match.group(3) else None
    day = int(match.group(4)) if match.group(4) else None

    if month and day:
        base = f"{day} {_MONTH_NUM_TO_GED[month]} {year:04d}"
    elif month:
        base = f"{_MONTH_NUM_TO_GED[month]} {year:04d}"
    else:
        base = f"{year:04d}"
    return f"ABT {base}" if approx else base


def _parse_gedcom_date(raw_value: str) -> str:
    raw = (raw_value or "").strip()
    if not raw:
        return ""

    approx = False
    upper = raw.upper()
    for prefix in ("ABT ", "EST ", "CAL ", "CA ", "CIRCA ", "~", "KB. ", "KB "):
        if upper.startswith(prefix):
            approx = True
            raw = raw[len(prefix) :].strip()
            upper = raw.upper()
            break

    # Handle range/qualifier prefixes gracefully by extracting the primary date
    for prefix in ("BEF ", "AFT "):
        if upper.startswith(prefix):
            approx = True
            raw = raw[len(prefix) :].strip()
            upper = raw.upper()
            break
    if upper.startswith("BET ") and " AND " in upper:
        approx = True
        idx = upper.index(" AND ")
        raw = raw[4:idx].strip()
        upper = raw.upper()

    # Exact DD MON YYYY
    m_dmy = re.match(r"^(\d{1,2})\s+([A-Z]{3})\s+(\d{4})$", upper)
    if m_dmy:
        day = int(m_dmy.group(1))
        month = _MONTH_GED_TO_NUM.get(m_dmy.group(2))
        year = int(m_dmy.group(3))
        if month and 1 <= year <= 2999:
            max_day = calendar.monthrange(year, month)[1]
            if 1 <= day <= max_day:
                return f"{'~' if approx else ''}{year:04d}-{month:02d}-{day:02d}"
        return ""

    # MON YYYY
    m_my = re.match(r"^([A-Z]{3})\s+(\d{4})$", upper)
    if m_my:
        month = _MONTH_GED_TO_NUM.get(m_my.group(1))
        year = int(m_my.group(2))
        if month and 1 <= year <= 2999:
            return f"{'~' if approx else ''}{year:04d}-{month:02d}"
        return ""

    # YYYY-MM-DD or YYYY.MM.DD
    m_iso = re.match(r"^(\d{4})[-./](\d{1,2})(?:[-./](\d{1,2}))?\.?$", raw)
    if m_iso:
        year = int(m_iso.group(1))
        month = int(m_iso.group(2))
        day = int(m_iso.group(3)) if m_iso.group(3) else None
        if 1 <= year <= 2999 and 1 <= month <= 12:
            if day is None:
                return f"{'~' if approx else ''}{year:04d}-{month:02d}"
            max_day = calendar.monthrange(year, month)[1]
            if 1 <= day <= max_day:
                return f"{'~' if approx else ''}{year:04d}-{month:02d}-{day:02d}"
        return ""

    # Plain 4-digit year fallback
    m_year = re.search(r"\b(\d{4})\b", raw)
    if m_year:
        year = int(m_year.group(1))
        if 1 <= year <= 2999:
            return f"{'~' if approx else ''}{year:04d}"

    return ""


def _format_gedcom_name(full_name: str) -> str:
    parts = full_name.strip().split()
    if len(parts) <= 1:
        return full_name.strip()
    return f"/{parts[0]}/ {' '.join(parts[1:])}"


def _clean_gedcom_name(raw_name: str) -> str:
    return " ".join(raw_name.replace("/", " ").split()).strip()


def _escape_gedcom_text(text: str) -> str:
    return text.replace("@", "@@")


def _unescape_gedcom_text(text: str) -> str:
    return text.replace("@@", "@")


def _emit_multiline(lines: list[str], level: int, tag: str, text: str) -> None:
    clean = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    rows = clean.split("\n")
    lines.append(f"{level} {tag} {_escape_gedcom_text(rows[0])}".rstrip())
    for extra in rows[1:]:
        lines.append(f"{level + 1} CONT {_escape_gedcom_text(extra)}".rstrip())


def _escape_gedcom_line_value(value: str) -> str:
    return f"@{value}" if value.startswith("@") else value


def _node_to_data(node: _GedNode, *, exclude_children: set[str] | None = None) -> dict[str, Any]:
    """Convert a GEDCOM subtree without recursion (imports may contain deep nesting)."""
    excluded = exclude_children or set()
    root: dict[str, Any] = {
        "tag": node.tag, "value": node.value, "xref": node.xref,
        "escaped_value": node.escaped_value, "children": [],
    }
    pending: list[tuple[_GedNode, dict[str, Any]]] = [(node, root)]
    while pending:
        current, target = pending.pop()
        children: list[dict[str, Any]] = []
        target["children"] = children
        for child in current.children:
            if current is node and child.tag in excluded:
                continue
            child_data: dict[str, Any] = {
                "tag": child.tag, "value": child.value, "xref": child.xref,
                "escaped_value": child.escaped_value, "children": [],
            }
            children.append(child_data)
            pending.append((child, child_data))
    return root

def _emit_saved_node(lines: list[str], node: dict[str, Any], level: int, parent_tag: str | None = None) -> None:
    pending = [(node, level, parent_tag)]
    while pending:
        current, current_level, current_parent = pending.pop()
        tag = str(current["tag"])
        value = str(current.get("value", ""))
        children = list(current.get("children", []))
        if current_parent == "NAME" and tag == "TYPE":
            normalized = value.strip().upper()
            allowed = {"AKA", "BIRTH", "IMMIGRANT", "MAIDEN", "MARRIED", "PROFESSIONAL", "RELIGIOUS", "OTHER"}
            if normalized in allowed:
                value = normalized
            elif not re.fullmatch(r"_[A-Za-z0-9_]+", value):
                value = "OTHER"
                if not any(str(child.get("tag", "")).upper() == "PHRASE" for child in children):
                    children.append({"tag": "PHRASE", "value": str(current.get("value", "")), "children": []})
        xref = current.get("xref")
        if current.get("escaped_value"):
            _emit_multiline(lines, current_level, tag, value)
        elif xref:
            line = f"{current_level} {xref} {tag}"
            if value:
                line += f" {_escape_gedcom_line_value(value)}"
            lines.append(line)
        elif _GEDCOM_POINTER_RE.fullmatch(value):
            lines.append(f"{current_level} {tag} {value}")
        else:
            _emit_multiline(lines, current_level, tag, value)
        for child in reversed(children):
            pending.append((child, current_level + 1, tag))

def _collect_retained_xrefs(value: Any, used: set[str]) -> None:
    """Reserve retained-record xrefs iteratively before allocating new identifiers."""
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            xref = current.get("xref")
            if "tag" in current and isinstance(xref, str) and _GEDCOM_POINTER_RE.fullmatch(xref):
                used.add(xref)
            pending.extend(current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend(current)

def _collect_retained_pointer_xrefs(value: Any, pointers: set[str]) -> None:
    """Collect retained pointer IDs so deleted targets cannot be silently reassigned."""
    pointer_tags = {"FAMC", "FAMS", "HUSB", "WIFE", "CHIL", "ASSO", "ALIA", "SOUR", "REPO", "SUBM"}
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            tag = str(current.get("tag") or "").upper()
            raw_value = current.get("value")
            if (
                tag in pointer_tags
                and not current.get("escaped_value")
                and isinstance(raw_value, str)
                and _GEDCOM_POINTER_RE.fullmatch(raw_value.strip())
            ):
                pointers.add(raw_value.strip())
            pending.extend(current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend(current)


def _validate_retained_metadata_references(
    metadata: dict[str, Any], targets: dict[str, set[str]]
) -> None:
    """Reject retained pointers whose target record is no longer present."""
    pointer_targets = {
        "FAMC": "FAM", "FAMS": "FAM", "HUSB": "INDI", "WIFE": "INDI",
        "CHIL": "INDI", "ASSO": "INDI", "ALIA": "INDI",
        "SOUR": "SOUR", "REPO": "REPO", "SUBM": "SUBM",
    }
    pending: list[Any] = [metadata]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            tag = str(current.get("tag") or "").upper()
            value = current.get("value")
            target_kind = pointer_targets.get(tag)
            if (
                target_kind
                and not current.get("escaped_value")
                and isinstance(value, str)
                and _GEDCOM_POINTER_RE.fullmatch(value.strip())
                and value.strip() not in targets.get(target_kind, set())
            ):
                raise PackageError(
                    f"A megőrzött GEDCOM {tag} hivatkozás célrekordja már nem létezik: {value.strip()}.",
                    code="UNRESOLVED_GEDCOM_REFERENCE",
                )
            pending.extend(current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend(current)


def _allocate_xref(
    preferred: str | None,
    prefix: str,
    index: int,
    used: set[str],
) -> str:
    if preferred and re.fullmatch(r"@[^@\s]+@", preferred) and preferred not in used:
        used.add(preferred)
        return preferred
    candidate_index = index
    candidate = f"@{prefix}{candidate_index}@"
    while candidate in used:
        candidate_index += 1
        candidate = f"@{prefix}{candidate_index}@"
    used.add(candidate)
    return candidate


def _emit_event(
    lines: list[str],
    tag: str,
    normalized_date: str,
    event_data: dict[str, Any] | None,
    *,
    value: str = "",
) -> None:
    data = event_data or {}
    extras = data.get("extra_structures", [])
    original_date = str(data.get("raw_date", ""))
    parsed_original_date = str(data.get("normalized_date", ""))
    date_value = (
        original_date
        if original_date and normalized_date == parsed_original_date
        else _format_gedcom_date(normalized_date)
    )
    date_extras = (
        data.get("date_extra_structures", [])
        if normalized_date == parsed_original_date else []
    )
    if not date_value and not extras and not date_extras and not value:
        return
    line = f"1 {tag}"
    if value:
        line += f" {_escape_gedcom_line_value(value)}"
    lines.append(line)
    if date_value:
        _emit_multiline(lines, 2, "DATE", date_value)
        for date_extra in date_extras:
            _emit_saved_node(lines, date_extra, 3, "DATE")
    for extra in extras:
        _emit_saved_node(lines, extra, 2)


def export_gedcom_text(
    *,
    tree_name: str,
    persons: list[Person],
    unions: list[UnionRecord],
    relations: list[ParentChild],
    sources: list[SourceRecord],
    person_sources: list[PersonSourceLink],
    gedcom_metadata: dict[str, dict[str, dict[str, Any]]] | None = None,
    unknown_parent_slots: list[Any] | None = None,
) -> str:
    """Serialize the active family tree into UTF-8 FamilySearch GEDCOM 7 text."""
    metadata = gedcom_metadata or {}
    person_metadata = metadata.get("person", {})
    union_metadata = metadata.get("union", {})
    source_metadata = metadata.get("source", {})
    used_xrefs: set[str] = set()
    _collect_retained_xrefs(metadata, used_xrefs)
    person_xref = {
        p.id: _allocate_xref(
            person_metadata.get(p.id, {}).get("original_xref"),
            "I",
            idx + 1,
            used_xrefs,
        )
        for idx, p in enumerate(persons)
    }
    source_xref = {
        s.id: _allocate_xref(
            source_metadata.get(s.id, {}).get("original_xref"),
            "S",
            idx + 1,
            used_xrefs,
        )
        for idx, s in enumerate(sources)
    }
    active_original_xrefs = set(person_xref.values()) | set(source_xref.values())
    active_original_xrefs.update(
        str(union_metadata.get(union.id, {}).get("original_xref"))
        for union in unions
        if union_metadata.get(union.id, {}).get("original_xref")
    )
    retained_pointer_xrefs: set[str] = set()
    _collect_retained_pointer_xrefs(metadata, retained_pointer_xrefs)
    used_xrefs.update(retained_pointer_xrefs - active_original_xrefs)

    unknown_slots = unknown_parent_slots or []
    # Build family groups: existing unions + synthetic single-parent families for unlinked relations
    families: list[dict[str, Any]] = []
    union_to_fam_idx: dict[str, int] = {}
    union_by_id = {union.id: union for union in unions}

    for u in unions:
        fam_idx = len(families)
        union_to_fam_idx[u.id] = fam_idx
        families.append(
            {
                "xref": _allocate_xref(
                    union_metadata.get(u.id, {}).get("original_xref"),
                    "F",
                    fam_idx + 1,
                    used_xrefs,
                ),
                "union_id": u.id,
                "partner1_id": u.partner1_id,
                "partner2_id": u.partner2_id,
                "status": u.status,
                "start_date": u.start_date,
                "end_date": u.end_date,
                "notes": u.notes,
                "children": [],  # known parent-child links only
                "unknown_slots": [],
                "unknown_parent": False,
            }
        )

    single_parent_fam_idx: dict[tuple[str, str | None], int] = {}
    seen_fam_child: set[tuple[int, str]] = set()
    person_famc: dict[str, list[tuple[str, str, str | None]]] = {}
    person_fams: dict[str, list[str]] = {}
    person_fams_metadata_xref: dict[tuple[str, str], str] = {}

    # Relation-only FAM records do not become unions in the data model. Keep
    # their original reciprocal FAMC/FAMS XREF so custom membership metadata
    # can be emitted on the corresponding synthetic record during export.
    famc_people_by_xref: dict[str, set[str]] = {}
    for child_id, child_data in person_metadata.items():
        for original_xref in child_data.get("family_links", {}).get("FAMC", {}):
            famc_people_by_xref.setdefault(original_xref, set()).add(child_id)
    relation_original_fam_by_pair: dict[tuple[str, str], str] = {}
    for child_id, child_data in person_metadata.items():
        for original_xref, parent_ids in child_data.get("relation_only_family_parents", {}).items():
            for parent_id in parent_ids:
                relation_original_fam_by_pair.setdefault((parent_id, child_id), original_xref)
    for parent_id, parent_data in person_metadata.items():
        for original_xref in parent_data.get("family_links", {}).get("FAMS", {}):
            for child_id in famc_people_by_xref.get(original_xref, set()):
                relation_original_fam_by_pair.setdefault((parent_id, child_id), original_xref)

    # Unknown-parent slots use a separate family-level extension. They are
    # deliberately not emitted as ordinary CHIL records, because GEDCOM would
    # otherwise assert parentage to every partner in the FAM record.
    for slot in unknown_slots:
        if slot.union_id and slot.union_id in union_to_fam_idx:
            fam_idx = union_to_fam_idx[slot.union_id]
        else:
            fam_idx = len(families)
            families.append({
                "xref": _allocate_xref(None, "F", fam_idx + 1, used_xrefs),
                "union_id": None,
                "partner1_id": None,
                "partner2_id": None,
                "status": "unknown",
                "start_date": "",
                "end_date": "",
                "notes": "",
                "children": [],
                "unknown_slots": [],
                "unknown_parent": True,
            })
        families[fam_idx]["unknown_slots"].append((slot.child_id, slot.relation_type))

    # Pre-register FAMS for unions
    for fam in families:
        if fam["partner1_id"]:
            person_fams.setdefault(fam["partner1_id"], []).append(fam["xref"])
        if fam["partner2_id"]:
            person_fams.setdefault(fam["partner2_id"], []).append(fam["xref"])

    relations_by_child: dict[str, list[ParentChild]] = {}
    for rel in relations:
        relations_by_child.setdefault(rel.child_id, []).append(rel)

    def union_can_represent_known_links(union_id: str, child_id: str) -> bool:
        union = union_by_id[union_id]
        required = {
            person_id for person_id in (union.partner1_id, union.partner2_id) if person_id
        }
        matching = [
            rel for rel in relations_by_child.get(child_id, [])
            if rel.parent_id in required
        ]
        # A FAM/CHIL record asserts the same pedigree for every listed partner.
        # Only combine links when the source explicitly assigns every partner
        # to this union and all recorded relationship types are identical.
        return (
            bool(required)
            and {rel.parent_id for rel in matching} == required
            and len(matching) == len(required)
            and all(rel.union_id == union_id for rel in matching)
            and len({rel.relation_type for rel in matching}) == 1
        )

    for rel in relations:
        target_union_id = rel.union_id if rel.union_id in union_to_fam_idx else None
        retained_famc_xref: str | None = None
        if target_union_id is not None and not union_can_represent_known_links(
            target_union_id, rel.child_id
        ):
            # This relationship must be emitted as a synthetic single-parent
            # family. Prefer provenance from the accepted relation-only source;
            # fall back to the original union XREF only when none was retained.
            retained_famc_xref = relation_original_fam_by_pair.get(
                (rel.parent_id, rel.child_id)
            ) or union_metadata.get(target_union_id, {}).get("original_xref")
            target_union_id = None
        elif target_union_id is None:
            retained_famc_xref = relation_original_fam_by_pair.get(
                (rel.parent_id, rel.child_id)
            )
        if target_union_id is not None:
            fam_idx = union_to_fam_idx[target_union_id]
        else:
            family_key = (rel.parent_id, retained_famc_xref)
            if family_key not in single_parent_fam_idx:
                fam_idx = len(families)
                xref = _allocate_xref(None, "F", fam_idx + 1, used_xrefs)
                single_parent_fam_idx[family_key] = fam_idx
                families.append(
                    {
                        "xref": xref,
                        "union_id": None,
                        "partner1_id": rel.parent_id,
                        "partner2_id": None,
                        "status": "unknown",
                        "start_date": "",
                        "end_date": "",
                        "notes": "",
                        "children": [],
                        "unknown_slots": [],
                        "unknown_parent": False,
                        "relation_only": True,
                    }
                )
                person_fams.setdefault(rel.parent_id, []).append(xref)
            fam_idx = single_parent_fam_idx[family_key]

        fam_xref = families[fam_idx]["xref"]
        if retained_famc_xref:
            person_fams_metadata_xref[(rel.parent_id, fam_xref)] = retained_famc_xref
        if (fam_idx, rel.child_id) not in seen_fam_child:
            seen_fam_child.add((fam_idx, rel.child_id))
            # seen_fam_child guarantees one known link per family/child pair;
            # appending directly avoids a repeated linear scan of the children list.
            families[fam_idx]["children"].append(
                (rel.child_id, rel.relation_type, [], True, rel.union_id)
            )
            person_famc.setdefault(rel.child_id, []).append(
                (fam_xref, rel.relation_type, retained_famc_xref)
            )

    person_by_id = {p.id: p for p in persons}
    sources_by_person: dict[str, list[PersonSourceLink]] = {}
    for link in person_sources:
        if link.source_id in source_xref:
            sources_by_person.setdefault(link.person_id, []).append(link)

    retained_targets = {
        "INDI": set(person_xref.values()),
        "FAM": {str(fam["xref"]) for fam in families},
        "SOUR": set(source_xref.values()),
        "REPO": {
            str(record.get("xref"))
            for record in metadata.get("dataset", {}).get("root", {}).get("extra_records", [])
            if str(record.get("tag", "")).upper() == "REPO" and record.get("xref")
        },
        "SUBM": {
            str(record.get("xref"))
            for record in metadata.get("dataset", {}).get("root", {}).get("extra_records", [])
            if str(record.get("tag", "")).upper() == "SUBM" and record.get("xref")
        },
    }
    validation_metadata = dict(metadata)
    validation_persons: dict[str, dict[str, Any]] = {}
    person_by_id_for_validation = {person.id: person for person in persons}
    for person_id, person_data in person_metadata.items():
        filtered = dict(person_data)
        person = person_by_id_for_validation.get(person_id)
        if person is not None and person.is_living:
            filtered["events"] = {
                tag: event for tag, event in person_data.get("events", {}).items()
                if tag != "DEAT"
            }
            filtered["extra_structures"] = [
                node for node in person_data.get("extra_structures", [])
                if str(node.get("tag", "")).upper() != "DEAT"
            ]
        validation_persons[person_id] = filtered
    validation_metadata["person"] = validation_persons
    _validate_retained_metadata_references(validation_metadata, retained_targets)

    lines: list[str] = [
        "0 HEAD",
        "1 SOUR Csaladfa",
        f"2 VERS {BACKEND_VERSION}",
        "2 NAME Családfa",
        "1 GEDC",
        "2 VERS 7.0.0",
        "1 SCHMA",
        "2 TAG _TREE https://github.com/felhosip-web/Csalad_fa/gedcom/v1/tree-name",
        "2 TAG _USTAT https://github.com/felhosip-web/Csalad_fa/gedcom/v1/union-status",
        "2 TAG _TYPE https://github.com/felhosip-web/Csalad_fa/gedcom/v1/source-type",
    ]
    _emit_multiline(lines, 1, "_TREE", tree_name or "Új családfa")

    for p in persons:
        xref = person_xref[p.id]
        lines.append(f"0 {xref} INDI")
        person_data = person_metadata.get(p.id, {})
        saved_names = person_data.get("names", [])
        if (
            saved_names
            and p.full_name == person_data.get("original_full_name", "")
            and p.birth_name == person_data.get("original_birth_name", "")
        ):
            for name_data in saved_names:
                _emit_saved_node(lines, name_data["node"], 1)
        else:
            _emit_multiline(lines, 1, "NAME", _format_gedcom_name(p.full_name))
            if p.birth_name.strip():
                _emit_multiline(lines, 1, "NAME", _format_gedcom_name(p.birth_name))
                lines.append("2 TYPE MAIDEN")
            for name_data in saved_names:
                if name_data.get("normalized") not in (
                    person_data.get("original_full_name", ""),
                    person_data.get("original_birth_name", ""),
                ):
                    _emit_saved_node(lines, name_data["node"], 1)

        sex = "M" if p.gender == "male" else "F" if p.gender == "female" else "X" if p.gender == "other" else "U"
        lines.append(f"1 SEX {sex}")

        person_events = person_data.get("events", {})
        _emit_event(lines, "BIRT", p.birth_date, person_events.get("BIRT"))
        death_event = None if p.is_living else person_events.get("DEAT")
        if not p.is_living and (p.death_date or death_event or not p.is_living):
            _emit_event(
                lines,
                "DEAT",
                p.death_date,
                death_event,
                value="Y" if not p.is_living and not p.death_date else "",
            )

        if p.notes.strip():
            _emit_multiline(lines, 1, "NOTE", p.notes)

        for extra in person_data.get("extra_structures", []):
            if p.is_living and str(extra.get("tag", "")).upper() == "DEAT":
                continue
            _emit_saved_node(lines, extra, 1)

        for fam_xref, rel_type, retained_famc_xref in person_famc.get(p.id, []):
            lines.append(f"1 FAMC {fam_xref}")
            pedi = {
                "biological": "BIRTH",
                "adoptive": "ADOPTED",
                "foster": "FOSTER",
            }.get(rel_type)
            if pedi:
                lines.append(f"2 PEDI {pedi}")
            elif rel_type in {"step", "guardian"}:
                lines.append("2 PEDI OTHER")
                _emit_multiline(lines, 3, "PHRASE", rel_type)
            metadata_famc_xref = retained_famc_xref or fam_xref
            for extra in person_data.get("family_links", {}).get("FAMC", {}).get(metadata_famc_xref, []):
                _emit_saved_node(lines, extra, 2)

        for fam_xref in dict.fromkeys(person_fams.get(p.id, [])):
            lines.append(f"1 FAMS {fam_xref}")
            metadata_fams_xref = person_fams_metadata_xref.get((p.id, fam_xref), fam_xref)
            for extra in person_data.get("family_links", {}).get("FAMS", {}).get(metadata_fams_xref, []):
                _emit_saved_node(lines, extra, 2)

        citation_metadata = person_data.get("citations", {})
        for link in sources_by_person.get(p.id, []):
            lines.append(f"1 SOUR {source_xref[link.source_id]}")
            if link.citation_note.strip():
                _emit_multiline(lines, 2, "PAGE", link.citation_note.strip())
            for extra in citation_metadata.get(link.source_id, []):
                _emit_saved_node(lines, extra, 2)

    for fam in families:
        lines.append(f"0 {fam['xref']} FAM")
        union_data = union_metadata.get(fam["union_id"], {}) if fam["union_id"] else {}
        p1_id = fam["partner1_id"]
        p2_id = fam["partner2_id"]
        p1 = person_by_id.get(p1_id) if p1_id else None
        p2 = person_by_id.get(p2_id) if p2_id else None

        husb_id: str | None = p1_id
        wife_id: str | None = p2_id
        if p1 and p1.gender == "female" and (not p2 or p2.gender != "female"):
            husb_id, wife_id = p2_id, p1_id

        if husb_id and husb_id in person_xref:
            lines.append(f"1 HUSB {person_xref[husb_id]}")
        if wife_id and wife_id in person_xref:
            lines.append(f"1 WIFE {person_xref[wife_id]}")
        if fam.get("relation_only"):
            lines.append("1 _FTREE_LINK_ONLY 2")

        status = fam["status"]
        if status and status != "unknown":
            _emit_multiline(lines, 1, "_USTAT", status)

        if status in ("married", "divorced", "widowed", "separated", "partner") or fam["start_date"]:
            if status != "unknown" or fam["start_date"]:
                _emit_event(
                    lines,
                    "MARR",
                    fam["start_date"],
                    union_data.get("events", {}).get("MARR"),
                    value="Y",
                )

        if status == "divorced" or fam["end_date"]:
            _emit_event(
                lines,
                "DIV",
                fam["end_date"],
                union_data.get("events", {}).get("DIV"),
                value="Y",
            )

        if fam["notes"].strip():
            _emit_multiline(lines, 1, "NOTE", fam["notes"])

        for extra in union_data.get("extra_structures", []):
            _emit_saved_node(lines, extra, 1)

        for child_entry in fam["children"]:
            child_id, rel_type = child_entry[:2]
            relation_union_id = child_entry[4] if len(child_entry) > 4 else None
            if child_id in person_xref:
                lines.append(f"1 CHIL {person_xref[child_id]}")
                lines.append(f"2 _PEDI {rel_type}")
                if fam.get("relation_only") and relation_union_id:
                    target_idx = union_to_fam_idx.get(relation_union_id)
                    if target_idx is None:
                        raise PackageError(
                            "A GEDCOM export nem tudja feloldani a szülőkapcsolat unióját.",
                            code="UNRESOLVED_GEDCOM_REFERENCE",
                        )
                    lines.append(f"2 _FTREE_UNION {families[target_idx]['xref']}")

        if fam.get("unknown_slots"):
            lines.append("1 _UNKPS Y")
            slots_by_child: dict[str, list[str]] = {}
            for child_id, unknown_type in fam["unknown_slots"]:
                if child_id in person_xref:
                    slots_by_child.setdefault(child_id, []).append(unknown_type)
            for child_id, unknown_types in slots_by_child.items():
                lines.append(f"2 CHIL {person_xref[child_id]}")
                for unknown_type in unknown_types:
                    lines.append(f"3 _UNKR {unknown_type}")


    for s in sources:
        xref = source_xref[s.id]
        source_data = source_metadata.get(s.id, {})
        lines.append(f"0 {xref} SOUR")
        _emit_multiline(lines, 1, source_data.get("title_tag", "TITL"), s.title)
        if s.reference.strip():
            _emit_multiline(lines, 1, source_data.get("reference_tag", "PUBL"), s.reference)
        _emit_multiline(lines, 1, "_TYPE", s.source_type)
        if s.notes.strip():
            _emit_multiline(lines, 1, "NOTE", s.notes)
        for extra in source_data.get("extra_structures", []):
            _emit_saved_node(lines, extra, 1)

    for extra_record in metadata.get("dataset", {}).get("root", {}).get("extra_records", []):
        _emit_saved_node(lines, extra_record, 0)
    lines.append("0 TRLR")
    return "\ufeff" + "\n".join(lines) + "\n"


def _header_value(text: str, parent_tag: str, target_tag: str) -> str:
    stack: list[tuple[int, str]] = []
    for raw_line in text.lstrip("\ufeff").splitlines():
        match = _GED_LINE_RE.match(raw_line)
        if not match:
            continue
        level, tag = int(match.group(1)), match.group(3).upper()
        value = match.group(4) or ""
        if level == 0:
            if tag != "HEAD":
                break
            stack = [(0, tag)]
            continue
        while stack and stack[-1][0] >= level:
            stack.pop()
        parent = stack[-1][1] if stack else ""
        if parent == parent_tag and tag == target_tag:
            return value.strip()
        stack.append((level, tag))
    return ""


def _is_gedcom7_header(text: str) -> bool:
    return _header_value(text, "GEDC", "VERS") in {"7.0", "7.0.0"}


def _decode_gedcom_bytes(raw_bytes: bytes) -> str:
    if not raw_bytes or not raw_bytes.strip():
        raise PackageError(
            "A kiválasztott GEDCOM (.ged) fájl üres.",
            code="EMPTY_GEDCOM",
            hint="Válassz ki egy érvényes, adatokat tartalmazó .ged fájlt.",
        )
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            decoded = raw_bytes.decode("utf-16")
            if _is_gedcom7_header(decoded):
                raise PackageError(
                    "A GEDCOM 7 fájl nem érvényes UTF-8 kódolású.",
                    code="INVALID_GEDCOM_ENCODING",
                )
            return decoded
        except UnicodeDecodeError as exc:
            raise PackageError(
                "A GEDCOM fájl karakterkódolása nem értelmezhető.",
                code="INVALID_GEDCOM_ENCODING",
                hint="Mentsd el a fájlt UTF-8 kódolással, majd próbáld meg újra.",
            ) from exc
    if b"\x00" in raw_bytes:
        raise PackageError(
            "A kiválasztott fájl nem szöveges GEDCOM (.ged) formátumú.",
            code="INVALID_GEDCOM",
            hint="Ellenőrizd, hogy nem sérült-e a fájl, vagy valóban .ged fájlt választottál-e ki.",
        )
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        header_preview = raw_bytes.decode("ascii", errors="replace")
        if _is_gedcom7_header(header_preview):
            raise PackageError(
                "A GEDCOM 7 fájl nem érvényes UTF-8 kódolású.",
                code="INVALID_GEDCOM_ENCODING",
                hint="A GEDCOM 7 kötelező UTF-8 kódolást használ.",
            ) from exc
        charset = _header_value(header_preview, "HEAD", "CHAR").upper()
        encoding = {
            "ANSI": "cp1250", "WINDOWS-1250": "cp1250",
            "WINDOWS-1252": "cp1252", "IBMPC": "cp437", "ASCII": "ascii",
        }.get(charset)
        if charset == "ANSEL":
            raise PackageError(
                "Az ANSEL kódolású GEDCOM fájl közvetlen importja nem támogatott.",
                code="UNSUPPORTED_GEDCOM_ENCODING",
            ) from exc
        for candidate in ((encoding,) if encoding else ("cp1250", "cp1252")):
            try:
                return raw_bytes.decode(candidate)
            except UnicodeDecodeError:
                continue
        raise PackageError(
            "A GEDCOM fájl karakterkódolása nem értelmezhető.",
            code="INVALID_GEDCOM_ENCODING",
        ) from exc


def _parse_gedcom_tree(
    text: str, *, strict: bool = False, version7: bool = False
) -> list[_GedNode]:
    roots: list[_GedNode] = []
    stack: list[_GedNode] = []
    trailer_seen = False

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        match = _GED_LINE_RE.match(raw_line)
        if not match:
            raise PackageError(
                f"A GEDCOM fájl hibás sort tartalmaz ({line_number}. sor).",
                code="INVALID_GEDCOM",
            )
        if trailer_seen:
            raise PackageError(
                "A GEDCOM lezáró TRLR rekord után további adat található.",
                code="INVALID_GEDCOM",
            )
        level = int(match.group(1))
        xref = match.group(2)
        tag = match.group(3).upper()
        value = (match.group(4) or "").rstrip("\r\n")
        if version7 and tag == "CONC":
            raise PackageError(
                f"A GEDCOM 7 fájl {line_number}. sora a GEDCOM 5.5.1 CONC tagjét használja.",
                code="INVALID_GEDCOM",
                hint="A GEDCOM 7 sorfolytatáshoz CONT tagot használ.",
            )
        escaped_value = bool(version7 and "@@" in value)
        if escaped_value:
            value = value.replace("@@", "@")

        if level > 0 and stack and level > stack[-1].level + 1:
            raise PackageError(
                f"A GEDCOM rekord szintje hibás ({line_number}. sor).",
                code="INVALID_GEDCOM",
            )
        if tag in ("CONT", "CONC"):
            if not stack or level != stack[-1].level + 1:
                raise PackageError(
                    f"A GEDCOM CONT/CONC sorhoz nem tartozik szöveges mező ({line_number}. sor).",
                    code="INVALID_GEDCOM",
                )
            if tag == "CONT":
                stack[-1].value = (
                    f"{stack[-1].value}\n{value}".lstrip("\n")
                    if stack[-1].value
                    else value
                )
                stack[-1].escaped_value = stack[-1].escaped_value or escaped_value
            else:
                stack[-1].value = f"{stack[-1].value}{value}"
                stack[-1].escaped_value = stack[-1].escaped_value or escaped_value
            continue

        node = _GedNode(
            level=level, tag=tag, value=value, xref=xref, escaped_value=escaped_value
        )
        if level == 0:
            if tag == "TRLR":
                trailer_seen = True
            roots.append(node)
            stack = [node]
            continue

        if strict and (not stack or level > stack[-1].level + 1):
            raise PackageError(
                f"A GEDCOM fájl {line_number}. sora hibás szintű.",
                code="INVALID_GEDCOM",
                hint="Minden alminta szintje legfeljebb eggyel lehet mélyebb az előzőnél.",
            )
        while stack and stack[-1].level >= level:
            stack.pop()
        if not stack:
            raise PackageError(
                f"A GEDCOM rekordnak nincs szülőrekordja ({line_number}. sor).",
                code="INVALID_GEDCOM",
            )
        stack[-1].children.append(node)
        stack.append(node)

    root_tags = [node.tag for node in roots]
    if not root_tags or root_tags[0] != "HEAD" or root_tags[-1] != "TRLR":
        raise PackageError(
            "A GEDCOM fájlból hiányzik a kezdő HEAD vagy a lezáró TRLR rekord.",
            code="INVALID_GEDCOM",
        )
    if root_tags.count("HEAD") != 1 or root_tags.count("TRLR") != 1:
        raise PackageError(
            "A GEDCOM fájl pontosan egy HEAD és egy TRLR rekordot tartalmazhat.",
            code="INVALID_GEDCOM",
        )

    header = _child_map(roots[0])
    if len(header.get("SOUR", [])) > 1 or (version7 and len(header.get("SOUR", [])) != 1):
        raise PackageError("A GEDCOM HEAD/SOUR mező hiányzik vagy ismétlődik.", code="INVALID_GEDCOM")
    if header.get("SOUR") and not header["SOUR"][0].value.strip():
        raise PackageError("A GEDCOM HEAD/SOUR mező üres.", code="INVALID_GEDCOM")
    if len(header.get("GEDC", [])) != 1:
        raise PackageError("A GEDCOM HEAD/GEDC mező hiányzik vagy ismétlődik.", code="INVALID_GEDCOM")
    gedc = _child_map(header["GEDC"][0])
    if len(gedc.get("VERS", [])) != 1:
        raise PackageError("A GEDCOM HEAD/GEDC/VERS mező hiányzik vagy ismétlődik.", code="INVALID_GEDCOM")
    version = gedc["VERS"][0].value.strip()
    if version7:
        if version not in {"7.0", "7.0.0"}:
            raise PackageError("A GEDCOM 7 verziómezője nem támogatott.", code="UNSUPPORTED_GEDCOM_VERSION")
    else:
        if version not in {"5.5", "5.5.1"}:
            raise PackageError("A GEDCOM-verzió nem támogatott.", code="UNSUPPORTED_GEDCOM_VERSION")
        if len(gedc.get("FORM", [])) > 1:
            raise PackageError("A GEDCOM HEAD/GEDC/FORM mező ismétlődik.", code="INVALID_GEDCOM")
        if gedc.get("FORM") and gedc["FORM"][0].value.strip().upper() != "LINEAGE-LINKED":
            raise PackageError("A GEDCOM fájl nem LINEAGE-LINKED formátumú.", code="UNSUPPORTED_GEDCOM_FORMAT")
        if len(header.get("CHAR", [])) != 1:
            raise PackageError("A GEDCOM HEAD/CHAR mező hiányzik vagy ismétlődik.", code="INVALID_GEDCOM")
        if header["CHAR"][0].value.strip().upper() not in {"UTF-8", "ANSI", "WINDOWS-1250", "WINDOWS-1252", "IBMPC", "ASCII"}:
            raise PackageError("A GEDCOM karakterkódolása nem támogatott.", code="UNSUPPORTED_GEDCOM_ENCODING")

    supported_roots = {"HEAD", "INDI", "FAM", "SOUR", "SUBM", "REPO", "TRLR"}
    for node in roots:
        if node.tag not in supported_roots:
            raise PackageError(
                f"A GEDCOM {node.tag} felső szintű rekordját ez az import nem tudja biztonságosan feldolgozni.",
                code="UNSUPPORTED_GEDCOM_RECORD",
            )
        if node.tag in {"INDI", "FAM", "SOUR", "SUBM", "REPO"} and not node.xref:
            raise PackageError(
                f"A GEDCOM {node.tag} rekordból hiányzik a kötelező XREF azonosító.",
                code="INVALID_GEDCOM",
            )
        if node.tag in {"HEAD", "TRLR"} and node.xref:
            raise PackageError(
                f"A GEDCOM {node.tag} rekord nem tartalmazhat XREF azonosítót.",
                code="INVALID_GEDCOM",
            )

    xrefs: set[str] = set()
    for node in roots:
        if node.xref:
            if node.xref in xrefs:
                raise PackageError(
                    f"A GEDCOM fájl duplikált XREF azonosítót tartalmaz: {node.xref}.",
                    code="DUPLICATE_GEDCOM_XREF",
                )
            xrefs.add(node.xref)

    return roots


def _child_map(node: _GedNode) -> dict[str, list[_GedNode]]:
    grouped: dict[str, list[_GedNode]] = {}
    for ch in node.children:
        grouped.setdefault(ch.tag, []).append(ch)
    return grouped


def _event_metadata(nodes: list[_GedNode]) -> dict[str, Any]:
    if not nodes:
        return {}
    node = nodes[0]
    children = _child_map(node)
    date_nodes = children.get("DATE", [])
    raw_date = date_nodes[0].value if date_nodes else ""
    return {
        "raw_date": raw_date,
        "normalized_date": _parse_gedcom_date(raw_date),
        "value": node.value,
        "date_extra_structures": (
            [_node_to_data(child) for child in date_nodes[0].children]
            if date_nodes else []
        ),
        "extra_structures": [
            _node_to_data(child) for child in node.children if child.tag != "DATE"
        ],
    }


def _infer_source_type(title: str, raw_type: str = "") -> str:
    clean = raw_type.strip().lower()
    if clean in ALLOWED_SOURCE_TYPES:
        return clean
    low = title.lower()
    if any(k in low for k in ("anyakönyv", "birth", "marriage", "death", "church", "egyházi", "keresztel")):
        return "registry"
    if any(k in low for k in ("fotó", "fénykép", "kép", "photo", "portrait")):
        return "photo"
    if any(k in low for k in ("elbeszélés", "interjú", "emlékezet", "oral", "mesél")):
        return "oral_history"
    return "document"


def _validate_record_references(roots: list[_GedNode]) -> None:
    people = {node.xref: node for node in roots if node.tag == "INDI"}
    families = {node.xref: node for node in roots if node.tag == "FAM"}
    sources = {node.xref for node in roots if node.tag == "SOUR"}
    submitters = {node.xref for node in roots if node.tag == "SUBM"}

    stack = [(node, None, node.tag) for node in reversed(roots)]
    unsupported_citations: list[tuple[str, str]] = []
    while stack:
        node, parent_tag, root_tag = stack.pop()
        if (
            node.tag == "NOTE"
            and root_tag in {"INDI", "FAM", "SOUR"}
            and not node.escaped_value
            and _GEDCOM_POINTER_RE.fullmatch(node.value.strip())
        ):
            raise PackageError(
                "A GEDCOM NOTE hivatkozásait ez az import nem tudja biztonságosan feldolgozni.",
                code="UNSUPPORTED_GEDCOM_RECORD",
            )
        if node.tag == "OBJE":
            raise PackageError(
                "A GEDCOM médiaobjektumait ez az import nem tudja biztonságosan feldolgozni.",
                code="UNSUPPORTED_GEDCOM_RECORD",
            )
        if node.tag == "SOUR" and parent_tag is not None and not (
            root_tag == "HEAD" and parent_tag == "HEAD"
        ):
            source_ref = node.value.strip()
            if _GEDCOM_POINTER_RE.fullmatch(source_ref) and source_ref not in sources:
                raise PackageError(
                    f"A GEDCOM rekord feloldhatatlan forráshivatkozást tartalmaz: {source_ref}.",
                    code="UNRESOLVED_GEDCOM_REFERENCE",
                )
            if not (root_tag == "INDI" and parent_tag == "INDI"):
                unsupported_citations.append((root_tag, parent_tag))
        stack.extend((child, node.tag, root_tag) for child in reversed(node.children))
    if unsupported_citations:
        root_tag, parent_tag = unsupported_citations[0]
        raise PackageError(
            f"A GEDCOM {root_tag}/{parent_tag}/SOUR forráshivatkozásait ez az import nem tudja megőrizni.",
            code="UNSUPPORTED_GEDCOM_RECORD",
        )

    def pointer(value: str, label: str) -> str:
        clean = value.strip()
        if not _GEDCOM_POINTER_RE.fullmatch(clean):
            raise PackageError(
                f"A GEDCOM {label} hivatkozás hibás formátumú: {value!r}.",
                code="INVALID_GEDCOM_REFERENCE",
            )
        return clean

    def single_values(node: _GedNode, tag: str) -> list[_GedNode]:
        values = _child_map(node).get(tag, [])
        if len(values) > 1:
            raise PackageError(
                f"A GEDCOM {node.tag} rekord ismétlődő {tag} mezőt tartalmaz.",
                code="INVALID_GEDCOM",
            )
        return values

    fam_members: dict[str, set[str]] = {}
    fam_children: dict[str, set[str]] = {}
    header_submitters = _child_map(roots[0]).get("SUBM", [])
    if len(header_submitters) > 1:
        raise PackageError("A GEDCOM HEAD rekord több SUBM hivatkozást tartalmaz.", code="INVALID_GEDCOM")
    if header_submitters:
        submitter_ref = pointer(header_submitters[0].value, "SUBM")
        if submitter_ref not in submitters:
            raise PackageError(
                f"A GEDCOM HEAD rekord feloldhatatlan SUBM hivatkozást tartalmaz: {submitter_ref}.",
                code="UNRESOLVED_GEDCOM_REFERENCE",
            )

    for family in families.values():
        cmap = _child_map(family)
        husbands = single_values(family, "HUSB")
        wives = single_values(family, "WIFE")
        for event_tag in ("MARR", "DIV"):
            for event in single_values(family, event_tag):
                dates = single_values(event, "DATE")
                if dates and not _parse_gedcom_date(dates[0].value):
                    raise PackageError(
                        f"A GEDCOM {family.xref} rekord érvénytelen {event_tag}/DATE mezőt tartalmaz.",
                        code="INVALID_GEDCOM_DATE",
                    )
        relation_only_nodes = [node for node in cmap.get("_FTREE_LINK_ONLY", []) if node.value.strip() == "2"]
        if relation_only_nodes and (
            len(relation_only_nodes) != 1
            or len(cmap.get("_FTREE_LINK_ONLY", [])) != 1
            or relation_only_nodes[0].value.strip() != "2"
            or bool(husbands) == bool(wives)
            or cmap.get("MARR")
            or cmap.get("DIV")
            or cmap.get("_USTAT")
            or bool(relation_only_nodes[0].children)
        ):
            raise PackageError(
                f"A GEDCOM {family.xref} rekord érvénytelen _FTREE_LINK_ONLY jelölést tartalmaz.",
                code="INVALID_GEDCOM_FAMILY",
            )
        if relation_only_nodes:
            unsupported_relation_only = [
                child.tag for child in family.children
                if child.tag not in {"HUSB", "WIFE", "CHIL", "_FTREE_LINK_ONLY"}
            ]
            if unsupported_relation_only:
                raise PackageError(
                    f"A GEDCOM {family.xref} relation-only rekordja nem támogatott metaadatot tartalmaz: {', '.join(unsupported_relation_only)}.",
                    code="UNSUPPORTED_GEDCOM_FAMILY_METADATA",
                    hint="A kapcsolat-only rekord metaadatait az import nem dobja el észrevétlenül.",
                )
        status_nodes = single_values(family, "_USTAT")
        if status_nodes and status_nodes[0].value.strip().lower() not in ALLOWED_UNION_STATUSES:
            raise PackageError(
                f"A GEDCOM {family.xref} rekord ismeretlen union állapotot tartalmaz.",
                code="INVALID_GEDCOM_FAMILY",
            )
        family_unknown_markers = [
            marker for marker in cmap.get("_UNKPS", [])
            if marker.value.strip().upper() == "Y"
        ]
        if len(family_unknown_markers) > 1:
            raise PackageError("A GEDCOM családi rekord ismétlődő _UNKPS Y mezőt tartalmaz.", code="INVALID_GEDCOM_FAMILY")
        unknown_parent = bool(family_unknown_markers)
        family_slot_children: list[tuple[str, list[str]]] = []
        seen_family_slot_types: dict[str, set[str]] = {}
        for marker in family_unknown_markers:
            for slot_child in marker.children:
                if slot_child.tag != "CHIL" or slot_child.children and any(
                    nested.tag != "_UNKR" or nested.children for nested in slot_child.children
                ):
                    raise PackageError(
                        f"A GEDCOM {family.xref} _UNKPS rekordja érvénytelen gyermek- vagy rokonsági metaadatot tartalmaz.",
                        code="INVALID_GEDCOM_FAMILY",
                    )
                child_ref = pointer(slot_child.value, "_UNKPS/CHIL")
                if child_ref not in people:
                    raise PackageError(
                        f"A GEDCOM {family.xref} _UNKP rekordja feloldhatatlan gyermekhivatkozást tartalmaz: {child_ref}.",
                        code="UNRESOLVED_GEDCOM_REFERENCE",
                    )
                relation_types = [
                    _normalize_gedcom_relation(item.value, "_UNKPS/CHIL/_UNKR")
                    for item in slot_child.children
                ] or ["biological"]
                seen_types = seen_family_slot_types.setdefault(child_ref, set())
                if len(set(relation_types)) != len(relation_types) or any(
                    relation_type in seen_types for relation_type in relation_types
                ):
                    raise PackageError(
                        f"A GEDCOM {family.xref} _UNKP rekordja ismétlődő gyermek/rokonsági típus párost tartalmaz.",
                        code="INVALID_GEDCOM_FAMILY",
                    )
                seen_types.update(relation_types)
                family_slot_children.append((child_ref, relation_types))
        child_unknown_flags: list[bool] = []
        for child_node in cmap.get("CHIL", []):
            child_map = _child_map(child_node)
            child_markers = [
                marker for marker in child_map.get("_UNKP", [])
                if marker.value.strip().upper() == "Y"
            ]
            if len(child_markers) > 1:
                raise PackageError("A GEDCOM CHIL rekord ismétlődő _UNKP Y mezőt tartalmaz.", code="INVALID_GEDCOM_FAMILY")
            unknown_relation_nodes = child_map.get("_UNKR", [])
            if unknown_relation_nodes and not child_markers:
                raise PackageError("A GEDCOM CHIL/_UNKR mezőhöz hiányzik a gyermek-szintű _UNKP Y jelölő.", code="INVALID_GEDCOM_FAMILY")
            unknown_relation_types = [
                _normalize_gedcom_relation(item.value, "CHIL/_UNKR")
                for item in unknown_relation_nodes
            ]
            if len(set(unknown_relation_types)) != len(unknown_relation_types):
                raise PackageError("A GEDCOM CHIL rekord ismétlődő _UNKR értéket tartalmaz.", code="INVALID_GEDCOM_FAMILY")
            child_unknown_flags.append(bool(child_markers))
        if husbands or wives:
            unsupported_child_metadata = [
                f"CHIL/{nested.tag}"
                for child_node in cmap.get("CHIL", [])
                for nested in child_node.children
                if not (
                    (
                        nested.tag == "_UNKP"
                        and nested.value.strip().upper() == "Y"
                        and not nested.children
                    )
                    or (nested.tag in {"_UNKR", "_PEDI", "_FTREE_UNION"} and not nested.children)
                )
            ]
            if unsupported_child_metadata:
                raise PackageError(
                    f"A GEDCOM {family.xref} rekord nem támogatott gyermek-metaadatot tartalmaz: {', '.join(unsupported_child_metadata)}.",
                    code="UNSUPPORTED_GEDCOM_CHIL_METADATA",
                    hint="A nem támogatott CHIL mezőket az import nem dobja el észrevétlenül.",
                )
        has_unknown_parent = bool(family_slot_children) or any(child_unknown_flags) or (
            unknown_parent and not (husbands or wives)
        )
        if not husbands and not wives and not has_unknown_parent:
            raise PackageError(
                f"A GEDCOM {family.xref} családi rekordja nem jelöl szülőt/partnert.",
                code="INVALID_GEDCOM_FAMILY",
            )
        if not husbands and not wives and has_unknown_parent:
            unsupported = [
                child.tag for child in family.children
                if child.tag != "CHIL"
                and not (
                    child.tag == "_UNKPS"
                    and child.value.strip().upper() == "Y"
                    and bool(child.children)
                )
            ]
            for child_node in cmap.get("CHIL", []):
                unsupported.extend(
                    f"CHIL/{nested.tag}"
                    for nested in child_node.children
                    if not (
                        (
                            nested.tag == "_UNKP"
                            and nested.value.strip().upper() == "Y"
                            and not nested.children
                        )
                        or (nested.tag in {"_UNKR", "_PEDI", "_FTREE_UNION"} and not nested.children)
                    )
                )
            if unsupported:
                raise PackageError(
                    f"A GEDCOM {family.xref} ismeretlen szülői családi rekordja nem támogatott metaadatot tartalmaz: {', '.join(unsupported)}.",
                    code="UNSUPPORTED_UNKNOWN_PARENT_METADATA",
                    hint="Az import nem dobja el észrevétlenül a családi jegyzeteket vagy egyedi mezőket.",
                )
        members: set[str] = set()
        for role, records in (("HUSB", husbands), ("WIFE", wives)):
            if not records:
                continue
            person_ref = pointer(records[0].value, role)
            if person_ref not in people:
                raise PackageError(
                    f"A GEDCOM {family.xref} rekord feloldhatatlan {role} hivatkozást tartalmaz: {person_ref}.",
                    code="UNRESOLVED_GEDCOM_REFERENCE",
                )
            members.add(person_ref)
        if len(members) != int(bool(husbands)) + int(bool(wives)):
            raise PackageError(
                f"A GEDCOM {family.xref} családi rekord ugyanazt a személyt jelöli mindkét partnerként.",
                code="INVALID_GEDCOM_FAMILY",
            )
        children: set[str] = set()
        for child_node in cmap.get("CHIL", []):
            child_ref = pointer(child_node.value, "CHIL")
            if child_ref not in people:
                raise PackageError(
                    f"A GEDCOM {family.xref} rekord feloldhatatlan CHIL hivatkozást tartalmaz: {child_ref}.",
                    code="UNRESOLVED_GEDCOM_REFERENCE",
                )
            if child_ref in children:
                raise PackageError(
                    f"A GEDCOM {family.xref} rekord ugyanazt a gyermeket többször sorolja fel.",
                    code="INVALID_GEDCOM_FAMILY",
                )
            if child_ref in members:
                raise PackageError(
                    f"A GEDCOM {family.xref} rekord egy személyt egyszerre jelöl partnerként és gyermekként.",
                    code="INVALID_GEDCOM_FAMILY",
                )
            custom_pedi = single_values(child_node, "_PEDI")
            if custom_pedi:
                _normalize_gedcom_relation(custom_pedi[0].value, "CHIL/_PEDI")
            children.add(child_ref)
        fam_members[str(family.xref)] = members
        fam_children[str(family.xref)] = children

    for person in people.values():
        cmap = _child_map(person)
        for tag in ("SEX", "BIRT", "DEAT"):
            single_values(person, tag)
        sex_nodes = cmap.get("SEX", [])
        if sex_nodes and sex_nodes[0].value.strip().upper() not in {"M", "F", "X", "U"}:
            raise PackageError(
                f"A GEDCOM {person.xref} rekord ismeretlen SEX értéket tartalmaz.",
                code="INVALID_GEDCOM_PERSON",
            )
        for event_tag in ("BIRT", "DEAT"):
            for event in cmap.get(event_tag, []):
                dates = single_values(event, "DATE")
                if dates and not _parse_gedcom_date(dates[0].value):
                    raise PackageError(
                        f"A GEDCOM {person.xref} rekord érvénytelen {event_tag}/DATE mezőt tartalmaz.",
                        code="INVALID_GEDCOM_DATE",
                    )
        for tag, memberships in (("FAMC", fam_children), ("FAMS", fam_members)):
            seen: set[str] = set()
            for membership in cmap.get(tag, []):
                family_ref = pointer(membership.value, tag)
                if family_ref not in families:
                    raise PackageError(
                        f"A GEDCOM {person.xref} rekord feloldhatatlan {tag} hivatkozást tartalmaz: {family_ref}.",
                        code="UNRESOLVED_GEDCOM_REFERENCE",
                    )
                if family_ref in seen:
                    raise PackageError(
                        f"A GEDCOM {person.xref} rekord ismétlődő {tag} hivatkozást tartalmaz.",
                        code="INVALID_GEDCOM_FAMILY",
                    )
                seen.add(family_ref)
                if str(person.xref) not in memberships[family_ref]:
                    raise PackageError(
                        f"A GEDCOM {person.xref} és {family_ref} családi hivatkozásai ellentmondásosak.",
                        code="INVALID_GEDCOM_FAMILY",
                    )
                if tag == "FAMC":
                    pedi_nodes = single_values(membership, "PEDI") or single_values(membership, "_PEDI")
                    if pedi_nodes:
                        if pedi_nodes[0].tag == "PEDI":
                            _parse_gedcom_pedi(pedi_nodes[0], "FAMC/PEDI")
                        else:
                            _normalize_gedcom_relation(pedi_nodes[0].value, "FAMC/PEDI")

def parse_gedcom_bytes(raw_bytes: bytes, *, override_tree_name: str | None = None) -> ParsedGedcomData:
    """Parse GEDCOM 5.5.1 or GEDCOM 7 bytes into the family-tree data model."""
    text = _decode_gedcom_bytes(raw_bytes)
    is_gedcom7 = _is_gedcom7_header(text)
    roots = _parse_gedcom_tree(text, strict=True, version7=is_gedcom7)
    if not roots or not any(r.tag in ("HEAD", "INDI", "FAM", "SOUR") for r in roots):
        raise PackageError(
            "A kiválasztott fájl nem tartalmaz érvényes GEDCOM szerkezetet.",
            code="INVALID_GEDCOM",
            hint="Ellenőrizd, hogy szabványos GEDCOM (.ged) fájlt töltöttél-e fel.",
        )

    _validate_record_references(roots)

    tree_name = (override_tree_name or "").strip() or "Importált családfa"
    sources: list[dict[str, Any]] = []
    source_metadata: dict[str, dict[str, Any]] = {}
    source_xref_to_id: dict[str, str] = {}
    inline_source_key_to_id: dict[tuple[str, str], str] = {}

    # 1. Header + Sources
    for node in roots:
        if node.tag == "HEAD" and not override_tree_name:
            cmap = _child_map(node)
            tree_tag = cmap.get("_TREE") or cmap.get("NOTE")
            if tree_tag and tree_tag[0].value.strip():
                tree_name_value = tree_tag[0].value.strip()
                if tree_tag[0].tag == "NOTE":
                    tree_name_value = (tree_name_value if is_gedcom7 else _unescape_gedcom_text(tree_name_value))
                tree_name = tree_name_value[:120]

        elif node.tag == "SOUR" and node.xref:
            cmap = _child_map(node)
            title = next(
                (cmap[tag][0] for tag in ("TITL", "ABBR", "TEXT") if cmap.get(tag)),
                None,
            )
            title_val = title.value.strip() if title and title.value.strip() else f"Forrás ({node.xref.strip('@')})"
            ref_node = (cmap.get("PUBL") or cmap.get("AUTH") or [None])[0]
            ref_val = ref_node.value.strip() if ref_node else ""
            raw_type = cmap["_TYPE"][0].value if "_TYPE" in cmap else ""
            note_val = "\n".join(
                (n.value if is_gedcom7 else _unescape_gedcom_text(n.value))
                for n in cmap.get("NOTE", [])
                if n.value.strip()
            )
            sid = f"ged_src_{len(sources) + 1}"
            source_xref_to_id[node.xref] = sid
            source_metadata[sid] = {
                "original_xref": node.xref,
                "title_tag": title.tag if title else "TITL",
                "reference_tag": ref_node.tag if ref_node else "PUBL",
                "extra_structures": [
                    _node_to_data(child)
                    for child in node.children
                    if child.tag
                    not in {
                        title.tag if title else "TITL",
                        ref_node.tag if ref_node else "PUBL",
                        "NOTE",
                        "_TYPE",
                    }
                ],
            }
            sources.append(
                {
                    "id": sid,
                    "source_type": _infer_source_type(title_val, raw_type),
                    "title": title_val[:200],
                    "reference": ref_val[:500],
                    "notes": note_val[:5000],
                }
            )

    # 2. Individuals
    persons: list[dict[str, Any]] = []
    person_metadata: dict[str, dict[str, Any]] = {}
    indi_xref_to_id: dict[str, str] = {}
    person_sources: list[dict[str, Any]] = []
    seen_person_source: set[tuple[str, str]] = set()
    indi_famc_pedi: dict[tuple[str, str], str] = {}

    for node in roots:
        if node.tag != "INDI":
            continue
        cmap = _child_map(node)
        name_nodes = cmap.get("NAME", [])
        full_name = ""
        birth_name = ""
        for idx, n in enumerate(name_nodes):
            cleaned = _clean_gedcom_name(n.value)
            if not cleaned:
                continue
            sub = _child_map(n)
            ntype = sub["TYPE"][0].value.strip().lower() if "TYPE" in sub else ""
            if idx == 0 and not full_name:
                full_name = cleaned
            elif ntype in ("maiden", "birth", "leánykori", "születési") or not birth_name:
                if cleaned != full_name:
                    birth_name = cleaned

        if not full_name:
            full_name = f"Ismeretlen személy ({(node.xref or str(len(persons) + 1)).strip('@')})"

        sex_raw = cmap["SEX"][0].value.strip().upper() if "SEX" in cmap else "U"
        gender = "male" if sex_raw == "M" else "female" if sex_raw == "F" else "other" if sex_raw == "X" else "unknown"

        birth_date = ""
        if "BIRT" in cmap:
            b_sub = _child_map(cmap["BIRT"][0])
            if "DATE" in b_sub:
                birth_date = _parse_gedcom_date(b_sub["DATE"][0].value)

        death_date = ""
        is_living = True
        if "DEAT" in cmap:
            is_living = False
            d_node = cmap["DEAT"][0]
            d_sub = _child_map(d_node)
            if "DATE" in d_sub:
                death_date = _parse_gedcom_date(d_sub["DATE"][0].value)

        notes = "\n".join(
            (n.value if is_gedcom7 else _unescape_gedcom_text(n.value))
            for n in cmap.get("NOTE", [])
            if n.value.strip()
        )[:5000]
        pid = f"ged_ind_{len(persons) + 1}"
        if node.xref:
            indi_xref_to_id[node.xref] = pid

        persons.append(
            {
                "id": pid,
                "full_name": full_name[:200],
                "birth_name": birth_name[:200],
                "gender": gender,
                "birth_date": birth_date,
                "death_date": death_date,
                "is_living": is_living,
                "notes": notes,
            }
        )
        person_metadata[pid] = {
            "original_xref": node.xref,
            "original_full_name": full_name,
            "original_birth_name": birth_name,
            "names": [
                {"normalized": _clean_gedcom_name(name.value), "node": _node_to_data(name)}
                for name in name_nodes
            ],
            "family_links": {
                tag: {
                    link.value.strip(): [
                        _node_to_data(child)
                        for child in link.children
                        if tag != "FAMC" or child.tag != "PEDI"
                    ]
                    for link in cmap.get(tag, [])
                    if link.value.strip()
                }
                for tag in ("FAMC", "FAMS")
            },
            "events": {
                "BIRT": _event_metadata(cmap.get("BIRT", [])),
                "DEAT": _event_metadata(cmap.get("DEAT", [])),
            },
            "extra_structures": [
                _node_to_data(child)
                for child in node.children
                if child.tag not in {"NAME", "SEX", "BIRT", "DEAT", "NOTE", "FAMC", "FAMS", "SOUR"}
            ]
            + [
                _node_to_data(extra_event)
                for event_tag in ("BIRT", "DEAT")
                for extra_event in cmap.get(event_tag, [])[1:]
            ],
            "citations": {},
        }

        for famc_node in cmap.get("FAMC", []):
            fam_xref = famc_node.value.strip()
            f_sub = _child_map(famc_node)
            if fam_xref and ("PEDI" in f_sub or "_PEDI" in f_sub):
                pedi_node = (f_sub.get("PEDI") or f_sub.get("_PEDI") or [None])[0]
                mapped_pedi = (
                    _parse_gedcom_pedi(pedi_node, "FAMC/PEDI")
                    if pedi_node.tag == "PEDI"
                    else _normalize_gedcom_relation(pedi_node.value, "FAMC/PEDI")
                )
                indi_famc_pedi[(fam_xref, pid)] = mapped_pedi

        for s_node in cmap.get("SOUR", []):
            s_val = s_node.value.strip()
            s_sub = _child_map(s_node)
            cit_node = (s_sub.get("PAGE") or s_sub.get("TEXT") or [None])[0]
            citation_note = cit_node.value.strip()[:500] if cit_node else ""
            sid: str | None = None
            if _GEDCOM_POINTER_RE.fullmatch(s_val) and s_val in source_xref_to_id:
                sid = source_xref_to_id[s_val]
            elif s_val:
                key = ("document", s_val[:200])
                if key not in inline_source_key_to_id:
                    sid = f"ged_src_{len(sources) + 1}"
                    inline_source_key_to_id[key] = sid
                    sources.append(
                        {
                            "id": sid,
                            "source_type": _infer_source_type(s_val),
                            "title": s_val[:200],
                            "reference": "",
                            "notes": "",
                        }
                    )
                else:
                    sid = inline_source_key_to_id[key]
            if sid and (pid, sid) not in seen_person_source:
                seen_person_source.add((pid, sid))
                person_sources.append(
                    {
                        "person_id": pid,
                        "source_id": sid,
                        "citation_note": citation_note,
                    }
                )
                person_metadata[pid]["citations"][sid] = [
                    _node_to_data(child)
                    for child in s_node.children
                    if child.tag not in {"PAGE", "TEXT"}
                ]

    if not persons:
        raise PackageError(
            "A GEDCOM fájl nem tartalmaz egyetlen személyt (INDI) sem.",
            code="EMPTY_GEDCOM_RECORDS",
            hint="Legalább egy személy bejegyzése szükséges a családfa betöltéséhez.",
        )

    # 3. Families -> Unions + ParentChild relations
    unions: list[dict[str, Any]] = []
    union_metadata: dict[str, dict[str, Any]] = {}
    relations: list[dict[str, Any]] = []
    unknown_parent_slots: list[dict[str, Any]] = []
    seen_rel: set[tuple[str, str]] = set()

    # Pre-assign stable IDs to real FAM union records so relation-only
    # families can preserve an explicit link back to their original union.
    family_union_id_by_xref: dict[str, str] = {}
    family_union_partners_by_xref: dict[str, set[str]] = {}
    for family_node in roots:
        if family_node.tag != "FAM":
            continue
        family_map = _child_map(family_node)
        if any(marker.value.strip() == "2" for marker in family_map.get("_FTREE_LINK_ONLY", [])):
            continue
        husband_ref = family_map["HUSB"][0].value.strip() if family_map.get("HUSB") else ""
        wife_ref = family_map["WIFE"][0].value.strip() if family_map.get("WIFE") else ""
        first_parent = indi_xref_to_id.get(husband_ref)
        second_parent = indi_xref_to_id.get(wife_ref)
        if first_parent is None and second_parent is not None:
            first_parent, second_parent = second_parent, None
        if first_parent and family_node.xref:
            family_union_id_by_xref[family_node.xref] = f"ged_uni_{len(family_union_id_by_xref) + 1}"
            family_union_partners_by_xref[family_node.xref] = {
                parent_id for parent_id in (first_parent, second_parent) if parent_id
            }

    for node in roots:
        if node.tag != "FAM":
            continue
        cmap = _child_map(node)
        unknown_parent_nodes = [
            marker for marker in cmap.get("_UNKPS", [])
            if marker.value.strip().upper() == "Y"
        ]
        if len(unknown_parent_nodes) > 1:
            raise PackageError("A GEDCOM családi rekord ismétlődő _UNKPS Y mezőt tartalmaz.", code="INVALID_GEDCOM_FAMILY")
        for tag in ("MARR", "DIV", "_USTAT"):
            if len(cmap.get(tag, [])) > 1:
                raise PackageError(
                    f"A GEDCOM {node.xref} rekord ismétlődő {tag} mezőt tartalmaz.",
                    code="INVALID_GEDCOM_FAMILY",
                )
        husb_xref = cmap["HUSB"][0].value.strip() if "HUSB" in cmap else ""
        wife_xref = cmap["WIFE"][0].value.strip() if "WIFE" in cmap else ""
        p1_id = indi_xref_to_id.get(husb_xref)
        p2_id = indi_xref_to_id.get(wife_xref)
        if p1_id is None and p2_id is not None:
            p1_id, p2_id = p2_id, None
        if p1_id is not None and p2_id == p1_id:
            p2_id = None

        start_date = ""
        if "MARR" in cmap:
            m_sub = _child_map(cmap["MARR"][0])
            if "DATE" in m_sub:
                start_date = _parse_gedcom_date(m_sub["DATE"][0].value)

        end_date = ""
        if "DIV" in cmap:
            d_sub = _child_map(cmap["DIV"][0])
            if "DATE" in d_sub:
                end_date = _parse_gedcom_date(d_sub["DATE"][0].value)

        raw_ustat = cmap["_USTAT"][0].value.strip().lower() if "_USTAT" in cmap else ""
        if raw_ustat in ALLOWED_UNION_STATUSES:
            status = raw_ustat
        elif "DIV" in cmap:
            status = "divorced"
        elif "MARR" in cmap:
            status = "married"
        else:
            status = "partner" if p2_id else "unknown"

        notes = "\n".join(
            (n.value if is_gedcom7 else _unescape_gedcom_text(n.value))
            for n in cmap.get("NOTE", [])
            if n.value.strip()
        )[:2000]

        union_id: str | None = None
        relation_only = any(marker.value.strip() == "2" for marker in cmap.get("_FTREE_LINK_ONLY", []))
        if p1_id and not relation_only:
            union_id = family_union_id_by_xref.get(node.xref or "")
            if union_id is None:
                raise PackageError(
                    f"A GEDCOM {node.xref} családi rekord unióazonosítója nem állítható elő.",
                    code="INVALID_GEDCOM_FAMILY",
                )
            unions.append(
                {
                    "id": union_id,
                    "partner1_id": p1_id,
                    "partner2_id": p2_id,
                    "status": status,
                    "start_date": start_date,
                    "end_date": end_date,
                    "notes": notes,
                }
            )
            union_metadata[union_id] = {
                "original_xref": node.xref,
                "events": {
                    "MARR": _event_metadata(cmap.get("MARR", [])),
                    "DIV": _event_metadata(cmap.get("DIV", [])),
                },
                "extra_structures": [
                    _node_to_data(child)
                    for child in node.children
                    if child.tag not in {"HUSB", "WIFE", "CHIL", "MARR", "DIV", "NOTE", "_USTAT"}
                    and not (
                        child.tag == "_UNKPS"
                        and child.value.strip().upper() == "Y"
                    )
                ]
                + [
                    _node_to_data(extra_event)
                    for event_tag in ("MARR", "DIV")
                    for extra_event in cmap.get(event_tag, [])[1:]
                ],
            }

        fam_xref = node.xref or ""
        for marker in unknown_parent_nodes:
            for slot_child in marker.children:
                child_id = indi_xref_to_id[slot_child.value.strip()]
                relation_types = [
                    _normalize_gedcom_relation(item.value, "_UNKPS/CHIL/_UNKR")
                    for item in slot_child.children
                ] or ["biological"]
                for unknown_type in relation_types:
                    unknown_parent_slots.append({
                        "child_id": child_id,
                        "union_id": union_id,
                        "relation_type": unknown_type,
                    })

        for chil_node in cmap.get("CHIL", []):
            child_xref = chil_node.value.strip()
            child_id = indi_xref_to_id.get(child_xref)
            if not child_id:
                continue
            c_sub = _child_map(chil_node)
            union_reference_nodes = c_sub.get("_FTREE_UNION", [])
            if len(union_reference_nodes) > 1 or (
                union_reference_nodes and not relation_only
            ):
                raise PackageError(
                    f"A GEDCOM {fam_xref} CHIL rekordja érvénytelen _FTREE_UNION hivatkozást tartalmaz.",
                    code="INVALID_GEDCOM_FAMILY",
                )
            relation_union_id = union_id
            if union_reference_nodes:
                target_union_xref = union_reference_nodes[0].value.strip()
                if not _GEDCOM_POINTER_RE.fullmatch(target_union_xref):
                    raise PackageError(
                        f"A GEDCOM CHIL/_FTREE_UNION hivatkozás hibás formátumú: {target_union_xref!r}.",
                        code="INVALID_GEDCOM_REFERENCE",
                    )
                relation_union_id = family_union_id_by_xref.get(target_union_xref)
                if relation_union_id is None:
                    raise PackageError(
                        f"A GEDCOM CHIL rekord feloldhatatlan unióhivatkozást tartalmaz: {target_union_xref}.",
                        code="UNRESOLVED_GEDCOM_REFERENCE",
                    )
                target_partners = family_union_partners_by_xref[target_union_xref]
                if not ({p1_id, p2_id} - {None}) & target_partners:
                    raise PackageError(
                        "A GEDCOM CHIL/_FTREE_UNION hivatkozás olyan unióra mutat, amelynek a szülője nem tagja.",
                        code="INVALID_GEDCOM_FAMILY",
                    )
            pedi_nodes = c_sub.get("_PEDI", [])
            if pedi_nodes:
                rel_type = _normalize_gedcom_relation(
                    pedi_nodes[0].value, "CHIL/_PEDI"
                )
            else:
                rel_type = indi_famc_pedi.get((fam_xref, child_id), "biological")

            child_unknown_nodes = [
                marker for marker in c_sub.get("_UNKP", [])
                if marker.value.strip().upper() == "Y"
            ]
            unknown_relation_nodes = c_sub.get("_UNKR", [])
            # Only the child-scoped marker is authoritative in the current
            # format. A family-level _UNKP Y may have been opaque metadata in
            # older exports, so preserve it without inventing unknown slots.
            if child_unknown_nodes and unknown_relation_nodes:
                unknown_types = [
                    _normalize_gedcom_relation(item.value, "CHIL/_UNKR")
                    for item in unknown_relation_nodes
                ]
            elif child_unknown_nodes:
                unknown_types = [rel_type]
            else:
                unknown_types = []
            if len(set(unknown_types)) != len(unknown_types):
                raise PackageError("A GEDCOM CHIL rekord ismétlődő _UNKR értéket tartalmaz.", code="INVALID_GEDCOM_FAMILY")
            for unknown_type in unknown_types:
                unknown_parent_slots.append({
                    "child_id": child_id,
                    "union_id": union_id,
                    "relation_type": unknown_type,
                })

            # A child-scoped unknown-parent marker without _PEDI represents
            # a placeholder only. It must not be promoted to known parent
            # links merely because the containing FAM record has partners.
            has_explicit_known_pedigree = bool(c_sub.get("_PEDI"))
            if not child_unknown_nodes or has_explicit_known_pedigree:
                for parent_id in (p1_id, p2_id):
                    if not parent_id or parent_id == child_id:
                        continue
                    if (child_id, parent_id) in seen_rel:
                        continue
                    seen_rel.add((child_id, parent_id))
                    relations.append(
                        {
                            "child_id": child_id,
                            "parent_id": parent_id,
                            "union_id": relation_union_id,
                            "relation_type": rel_type,
                        }
                    )
                    if relation_only:
                        # Keep provenance only for the first accepted known
                        # relationship. Placeholder and duplicate entries must
                        # never claim ownership of its membership metadata.
                        person_metadata[child_id].setdefault(
                            "relation_only_family_parents", {}
                        ).setdefault(
                            fam_xref,
                            [],
                        )
                        retained_parents = person_metadata[child_id][
                            "relation_only_family_parents"
                        ][fam_xref]
                        if parent_id not in retained_parents:
                            retained_parents.append(parent_id)

    extra_records = [
        _node_to_data(node)
        for node in roots
        if node.tag not in {"HEAD", "TRLR", "INDI", "FAM", "SOUR"}
    ]
    return ParsedGedcomData(
        tree_name=tree_name,
        persons=persons,
        unions=unions,
        relations=relations,
        unknown_parent_slots=unknown_parent_slots,
        sources=sources,
        person_sources=person_sources,
        metadata={
            "person": person_metadata,
            "union": union_metadata,
            "source": source_metadata,
            "dataset": {"root": {"extra_records": extra_records}},
        },
        extra_records=extra_records,
    )
