#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pydicom>=3", "numpy", "pillow", "textual>=1"]
# ///
"""Export images from Orthanc as windowed PNGs laid out for AI agents to read.

Targets may be Orthanc IDs, PatientIDs, Study/Series/SOP Instance UIDs or
accession numbers. Every series becomes a folder of 8-bit PNGs in anatomical
order plus an overview contact sheet and a series.json describing geometry,
windows and each image; README.md and manifest.json index the whole export.

Run without targets to browse the server (search, page, select patients, studies or
series, reuse recent selections) in a terminal UI; --list prints pages for scripts
and AI agents, and --recent lists or repeats earlier export selections.
"""

import argparse
import concurrent.futures
import datetime as dt
import fnmatch
import io
import json
import math
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

try:
    import numpy as np
    import pydicom
    from PIL import Image, ImageDraw, ImageFont
    from pydicom.pixels import apply_color_lut, apply_voi_lut
except ImportError as exc:
    np = pydicom = Image = ImageDraw = ImageFont = None
    IMPORT_ERROR = exc
else:
    IMPORT_ERROR = None


DEFAULT_URL = os.environ.get("ORTHANC_URL", "http://localhost:8042")
EXPLICIT_LITTLE_ENDIAN = "1.2.840.10008.1.2.1"
# Uncompressed (and deflated) syntaxes pydicom reads without codecs, so Orthanc needn't transcode them.
NATIVE_SYNTAXES = {"1.2.840.10008.1.2", EXPLICIT_LITTLE_ENDIAN, "1.2.840.10008.1.2.2", "1.2.840.10008.1.2.1.99"}
ORTHANC_ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{8}){4}$")
LEVELS = ("patient", "study", "series")
NON_IMAGE_MODALITIES = {
    "SR", "PR", "KO", "DOC", "REG", "RTSTRUCT", "RTPLAN", "RTRECORD", "FID", "PLAN", "AU", "ECG",
}
HEAD_WORDS = ("HEAD", "BRAIN", "SKULL", "NEURO", "WILLIS", "COW", "ORBIT", "SINUS", "CRANI")
ANGIO_WORDS = ("CTA", "ANGIO", "WILLIS", "COW", "ARTERIAL")
HEAD_CT_WINDOWS = {"brain": (40, 80), "bone": (600, 2800)}
BODY_CT_WINDOWS = {"soft-tissue": (50, 400), "lung": (-600, 1500), "bone": (400, 1800)}
ANGIO_CT_WINDOW = {"angio": (200, 700)}
FLAT_RENDERINGS = {"default", "color"}
AXIS_NAMES = ("x", "y", "z")
PLANE_BY_AXIS = ("SAGITTAL", "CORONAL", "AXIAL")
THUMB_SIZE = 256


class ExportError(Exception):
    pass


class Orthanc:
    def __init__(self, url):
        self.url = url.rstrip("/")
        self.syntaxes = {}

    def _request(self, path, body=None):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        request = urllib.request.Request(self.url + path, data=data, method="GET" if data is None else "POST")
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise ExportError(f"Orthanc {request.method} {path} failed: HTTP {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise ExportError(f"Cannot reach Orthanc at {self.url}: {exc.reason}") from exc

    def get(self, path):
        return json.loads(self._request(path))

    def post(self, path, body):
        return json.loads(self._request(path, body))

    def try_get(self, path):
        try:
            return self.get(path)
        except ExportError:
            return None

    def series_instances(self, series_id):
        """Expanded instances of a series, minus those Orthanc recorded as having no pixel data.

        Returns (instances, number dropped). Needs Orthanc >= 1.12.5 for the filter; older
        servers fall back to listing every instance.
        """
        try:
            instances = self.post("/tools/find", {"Level": "Instance", "Query": {}, "ParentSeries": series_id,
                                                  "ResponseContent": ["MainDicomTags", "Metadata"]})
        except ExportError:
            instances = None
        if not instances or not all(isinstance(i, dict) and "Metadata" in i for i in instances):
            return self.get(f"/series/{series_id}/instances?expand"), 0
        # Instances stored before Orthanc recorded PixelDataOffset lack it too, so only filter when it is in use.
        self.syntaxes.update((i["ID"], i["Metadata"].get("TransferSyntax")) for i in instances)
        if any("PixelDataOffset" in i["Metadata"] for i in instances):
            kept = [i for i in instances if "PixelDataOffset" in i["Metadata"]]
            return kept, len(instances) - len(kept)
        return instances, 0

    def instance_file(self, instance_id):
        # Ask Orthanc to decompress so pydicom needs no codec plugins; fall back to the stored file.
        if self.syntaxes.get(instance_id) in NATIVE_SYNTAXES:
            return self._request(f"/instances/{instance_id}/file")
        try:
            return self._request(f"/instances/{instance_id}/file?transcode={EXPLICIT_LITTLE_ENDIAN}")
        except ExportError:
            return self._request(f"/instances/{instance_id}/file")


# --- Target resolution -----------------------------------------------------------------------

def level_path(level):
    return {"patient": "patients", "study": "studies", "series": "series"}[level]


def resolve_target(orthanc, text, level="auto"):
    """Return [(level, orthanc_id)] for an Orthanc ID, DICOM identifier or accession number."""
    wanted = LEVELS if level == "auto" else (level,)
    text = text.strip()
    if ORTHANC_ID.match(text):
        for lvl in wanted:
            if orthanc.try_get(f"/{level_path(lvl)}/{text}") is not None:
                return [(lvl, text)]
        instance = orthanc.try_get(f"/instances/{text}") if level in ("auto", "series") else None
        if instance:
            return [("series", instance["ParentSeries"])]

    found = []
    for match in orthanc.post("/tools/lookup", text.encode()):
        lvl = match["Type"].lower()
        if lvl == "instance" and level in ("auto", "series"):
            found.append(("series", orthanc.get(f"/instances/{match['ID']}")["ParentSeries"]))
        elif lvl in wanted:
            found.append((lvl, match["ID"]))
    if not found and level in ("auto", "study"):
        studies = orthanc.post("/tools/find", {"Level": "Study", "Query": {"AccessionNumber": text}})
        found = [("study", study_id) for study_id in studies]
    if not found:
        raise ExportError(f"No {'resource' if level == 'auto' else level} found for {text!r}")
    return list(dict.fromkeys(found))


def expand_to_series(orthanc, level, orthanc_id):
    if level == "series":
        return [orthanc_id]
    if level == "study":
        return orthanc.get(f"/studies/{orthanc_id}")["Series"]
    studies = orthanc.get(f"/patients/{orthanc_id}")["Studies"]
    return [s for study in studies for s in expand_to_series(orthanc, "study", study)]


# --- Browsing and search ---------------------------------------------------------------------

SEARCH_HELP = "words match name, patient ID, accession, description or UID; filters: mod:CT date:2024-01..2024-06"
STUDY_SEARCH_FIELDS = ("PatientName", "PatientID", "AccessionNumber", "StudyDescription", "StudyInstanceUID")
PATIENT_SEARCH_FIELDS = ("PatientName", "PatientID")
SEARCH_CAP = 5000


def person_name(value):
    parts = [p.strip() for p in (value or "").split("^")]
    family, given = parts[0], " ".join(p for p in parts[1:] if p)
    return f"{family}, {given}" if family and given else family or given


def dicom_date_range(text):
    """'2024', '2024-03', '2024-03-05', 'A..B', 'A..' or '..B' → a DICOM date range such as '20240301-20240331'."""
    def bound(value, end):
        digits = value.replace("-", "")
        if not re.fullmatch(r"\d{4}(\d{2}(\d{2})?)?", digits):
            raise ValueError(f"bad date {value!r}; use YYYY, YYYY-MM or YYYY-MM-DD")
        year, month = int(digits[:4]), int(digits[4:6] or (12 if end else 1))
        if len(digits) == 8:
            day = int(digits[6:])
        else:
            day = (dt.date(year + month // 12, month % 12 + 1, 1) - dt.timedelta(days=1)).day if end else 1
        try:
            return dt.date(year, month, day).strftime("%Y%m%d")
        except ValueError:
            raise ValueError(f"bad date {value!r}") from None

    start, dots, stop = text.partition("..")
    if not dots:
        start = stop = text
    if not start and not stop:
        raise ValueError("empty date range")
    return f"{bound(start, False) if start else ''}-{bound(stop, True) if stop else ''}"


def parse_search(text):
    spec = {"terms": [], "modality": None, "date": None}
    for token in (text or "").split():
        key, sep, value = token.partition(":")
        if sep and value and key.lower() in ("mod", "modality"):
            spec["modality"] = value.upper()
        elif sep and value and key.lower() == "date":
            spec["date"] = dicom_date_range(value)
        else:
            spec["terms"].append(token)
    return spec


def term_pattern(term):
    return f"*{term.strip('*')}*"


def matches_terms(terms, *values):
    haystack = " ".join(v for v in values if v).replace("^", " ").lower()
    return all(fnmatch.fnmatchcase(haystack, f"*{term_pattern(t.lower())}*") for t in terms)


def searchable_text(row):
    keys = ("patient_name", "patient_id", "accession", "description", "study_uid", "date")
    return [str(row[k]) for k in keys if row.get(k)] + list(row.get("modalities", []))


def study_row(item):
    tags, patient = item.get("MainDicomTags", {}), item.get("PatientMainDicomTags", {})
    requested = item.get("RequestedTags", {})
    date = parse_date(tags.get("StudyDate"))
    modalities = requested.get("ModalitiesInStudy")
    series = requested.get("NumberOfStudyRelatedSeries")
    images = requested.get("NumberOfStudyRelatedInstances")
    return {
        "level": "study", "id": item["ID"], "patient_orthanc_id": item.get("ParentPatient"),
        "date": date.isoformat() if date else None, "time": tags.get("StudyTime"),
        "patient_name": person_name(patient.get("PatientName")), "patient_id": patient.get("PatientID"),
        "sex": patient.get("PatientSex") or None, "age": age_years(parse_date(patient.get("PatientBirthDate")), date, False),
        "modalities": sorted(set(modalities.split("\\")) - {""}) if modalities else [],
        "description": (tags.get("StudyDescription") or "").strip() or None,
        "accession": tags.get("AccessionNumber") or None, "study_uid": tags.get("StudyInstanceUID"),
        "series": int(series) if series else len(item.get("Series", [])) or None,
        "images": int(images) if images else None,
    }


def patient_row(item):
    tags, requested = item.get("MainDicomTags", {}), item.get("RequestedTags", {})
    birth = parse_date(tags.get("PatientBirthDate"))
    studies = requested.get("NumberOfPatientRelatedStudies")
    return {
        "level": "patient", "id": item["ID"], "patient_name": person_name(tags.get("PatientName")),
        "patient_id": tags.get("PatientID"), "sex": tags.get("PatientSex") or None,
        "birth_date": birth.isoformat() if birth else None,
        "studies": int(studies) if studies else len(item.get("Studies", [])) or None,
    }


def series_row(item):
    tags, requested = item.get("MainDicomTags", {}), item.get("RequestedTags", {})
    number = first_number(tags.get("SeriesNumber"))
    images = requested.get("NumberOfSeriesRelatedInstances")
    date = parse_date(tags.get("SeriesDate"))
    return {
        "level": "series", "id": item["ID"], "study_orthanc_id": item.get("ParentStudy"),
        "number": int(number) if number is not None else None, "modality": tags.get("Modality"),
        "description": (tags.get("SeriesDescription") or "").strip() or None,
        "date": date.isoformat() if date else None, "time": tags.get("SeriesTime"),
        "images": int(images) if images else len(item.get("Instances", [])) or None,
    }


def row_label(row, kind=True):
    """Human-readable one-liner for a listing row, prefixed with its level unless kind=False."""
    if row["level"] == "patient":
        text = f"{row['patient_name'] or '?'} ({row['patient_id'] or 'no ID'})"
    elif row["level"] == "study":
        what = row["description"] or "/".join(row["modalities"]) or "study"
        text = f"{row['date'] or 'no date'} {row['patient_name'] or '?'}: {what}"
    else:
        number = row["number"] if row["number"] is not None else "?"
        text = f"{number} {row['modality'] or ''} {row['description'] or ''}".strip()
        if row.get("study_label"):
            return f"{row['study_label']} › Series {text}" if kind else text
    return f"{row['level'].capitalize()} {text}" if kind else text


def sex_age(row):
    age = f"{row['age']}y" if row.get("age") is not None else ""
    return f"{row.get('sex') or '?'} {age}".strip()


COLUMNS = {
    "studies": [("Date", lambda r: r["date"] or ""), ("Patient", lambda r: r["patient_name"]),
                ("Patient ID", lambda r: r["patient_id"] or ""), ("Sex/age", sex_age),
                ("Modalities", lambda r: ",".join(r["modalities"])), ("Description", lambda r: r["description"] or ""),
                ("Accession", lambda r: r["accession"] or ""), ("Series", lambda r: r["series"] or ""),
                ("Images", lambda r: r["images"] or "")],
    "patients": [("Patient", lambda r: r["patient_name"]), ("Patient ID", lambda r: r["patient_id"] or ""),
                 ("Sex", lambda r: r["sex"] or ""), ("Born", lambda r: r["birth_date"] or ""),
                 ("Studies", lambda r: r["studies"] or "")],
    "series": [("#", lambda r: "" if r["number"] is None else r["number"]), ("Modality", lambda r: r["modality"] or ""),
               ("Description", lambda r: r["description"] or ""), ("Date", lambda r: r["date"] or ""),
               ("Images", lambda r: r["images"] or "")],
}


class Catalog:
    """Paged, searchable listings of an Orthanc server's patients, studies and series."""

    STUDY_TAGS = ["ModalitiesInStudy", "NumberOfStudyRelatedSeries", "NumberOfStudyRelatedInstances"]

    def __init__(self, orthanc):
        self.orthanc = orthanc

    def _find(self, level, query, **extra):
        return self.orthanc.post("/tools/find", {"Level": level, "Query": query, "CaseSensitive": False, **extra})

    def _search(self, level, spec, base_query, fields, page, page_size, row, sort_key, reverse, order_by, extra):
        """Server-side paging when only exact filters apply; free-text words need several queries
        (Orthanc ANDs query fields), so their union is filtered, sorted and paged here."""
        content = {"ResponseContent": ["MainDicomTags", "RequestedTags", "Parent"], **extra}
        if not spec["terms"]:
            try:
                total = self.orthanc.post("/tools/count-resources", {"Level": level, "Query": base_query,
                                                                     "CaseSensitive": False, **extra})["Count"]
                items = self._find(level, base_query, OrderBy=order_by, Since=page * page_size,
                                   Limit=page_size, **content)
                return [row(i) for i in items], total
            except ExportError:
                pass  # Orthanc < 1.12.5: no count/order support, so page locally
        found = {}
        term = max(spec["terms"], key=len) if spec["terms"] else None
        for field in fields if term else (None,):
            if field and field.endswith("UID"):
                if not re.fullmatch(r"\d+(\.\d+)+", term):
                    continue  # Orthanc only matches UIDs exactly
                query = dict(base_query, **{field: term})
            else:
                query = dict(base_query, **({field: term_pattern(term)} if field else {}))
            for item in self._find(level, query, Limit=SEARCH_CAP, **content):
                found.setdefault(item["ID"], item)
        rows = [row(i) for i in found.values()]
        rows = [r for r in rows if matches_terms(spec["terms"], *searchable_text(r))]
        rows.sort(key=sort_key, reverse=reverse)
        return rows[page * page_size:(page + 1) * page_size], len(rows)

    def studies(self, search="", page=0, page_size=20, patient=None):
        spec = parse_search(search)
        query = {}
        if spec["modality"]:
            query["ModalitiesInStudy"] = spec["modality"]
        if spec["date"]:
            query["StudyDate"] = spec["date"]
        extra = {"RequestedTags": self.STUDY_TAGS}
        if patient:
            extra["ParentPatient"] = patient
        order = [{"Type": "DicomTag", "Key": "StudyDate", "Direction": "DESC"},
                 {"Type": "DicomTag", "Key": "StudyTime", "Direction": "DESC"}]

        return self._search("Study", spec, query, STUDY_SEARCH_FIELDS, page, page_size, study_row,
                            lambda r: (r["date"] or "", r["time"] or ""), True, order, extra)

    def patients(self, search="", page=0, page_size=20):
        spec = parse_search(search)
        if spec["modality"] or spec["date"]:
            raise ValueError("mod: and date: filters apply to studies, not patients")
        order = [{"Type": "DicomTag", "Key": "PatientName", "Direction": "ASC"}]
        return self._search("Patient", spec, {}, PATIENT_SEARCH_FIELDS, page, page_size, patient_row,
                            lambda r: (r["patient_name"].lower(), r["patient_id"] or ""), False, order,
                            {"RequestedTags": ["NumberOfPatientRelatedStudies"]})

    def series(self, study):
        items = self._find("Series", {}, ParentStudy=study, ResponseContent=["MainDicomTags", "RequestedTags", "Parent"],
                           RequestedTags=["NumberOfSeriesRelatedInstances"])
        rows = [series_row(i) for i in items]
        return sorted(rows, key=lambda r: (math.inf if r["number"] is None else r["number"], r["time"] or ""))

    def describe(self, level, orthanc_id):
        """A listing row for one resource, or None if it is no longer on the server."""
        item = self.orthanc.try_get(f"/{level_path(level)}/{orthanc_id}")
        if item is None:
            return None
        if level == "patient":
            return patient_row(item)
        if level == "study":
            return study_row(item)
        row = series_row(item)
        study = self.orthanc.try_get(f"/studies/{item['ParentStudy']}")
        row["study_label"] = row_label(study_row(study), kind=False) if study else None
        return row


def format_table(kind, rows, start=1):
    header = ["#"] + [title for title, _ in COLUMNS[kind]] + ["Orthanc ID"]
    lines = [[str(start + i)] + [str(get(r)) for _, get in COLUMNS[kind]] + [r["id"]] for i, r in enumerate(rows)]
    limits = {"Patient": 28, "Patient ID": 16, "Description": 36, "Accession": 16}
    widths = [min(limits.get(h, 99), max(len(x) for x in col)) for h, col in zip(header, zip(header, *lines))]

    def fit(text, width):
        return text if len(text) <= width else text[:width - 1] + "…"

    return "\n".join("  ".join(fit(c, w).ljust(w) for c, w in zip(line, widths)).rstrip() for line in [header] + lines)


# --- Recent selections -----------------------------------------------------------------------

HISTORY_LIMIT = 20


def history_path():
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "rp-connect" / "export-history.json"


def load_history(path, url=None):
    """Recent export selections, newest first (only those for `url` when given)."""
    try:
        entries = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    entries = [e for e in entries if isinstance(e, dict) and e.get("items")]
    return [e for e in entries if url is None or e.get("orthanc") == url.rstrip("/")]


def record_history(path, items, out, url):
    """Remember a selection as (level, Orthanc ID) pairs only, so no patient details are stored."""
    items = [{"level": level, "id": orthanc_id} for level, orthanc_id in dict.fromkeys(items)]
    url = url.rstrip("/")
    entries = [e for e in load_history(path) if not (e.get("orthanc") == url and e["items"] == items)]
    entries.insert(0, {"when": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                       "orthanc": url, "out": str(Path(out).resolve()), "items": items})
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries[:HISTORY_LIMIT], indent=1))
    tmp.replace(path)


def selection_summary(levels):
    counts = {}
    for level in levels:
        counts[level] = counts.get(level, 0) + 1
    plural = {"patient": "patients", "study": "studies", "series": "series"}
    return ", ".join(f"{n} {level if n == 1 else plural[level]}" for level, n in counts.items())


def history_summary(entry):
    when = entry["when"][:16].replace("T", " ")
    return f"{when}  {selection_summary(i['level'] for i in entry['items'])} → {Path(entry['out']).name}"


# --- Pure helpers ----------------------------------------------------------------------------

def slug(text, limit=40):
    value = re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").upper()
    return value[:limit].rstrip("-") or "UNTITLED"


def parse_numbers(value):
    if value is None or value == "":
        return None
    try:
        if isinstance(value, str):
            return [float(p) for p in value.split("\\")]
        return [float(p) for p in value] if hasattr(value, "__iter__") else [float(value)]
    except (TypeError, ValueError):
        return None


def first_number(value):
    numbers = parse_numbers(value)
    return numbers[0] if numbers else None


def parse_date(value):
    try:
        return dt.datetime.strptime((value or "")[:8], "%Y%m%d").date()
    except ValueError:
        return None


def age_years(birth, on, anonymise):
    if not birth or not on:
        return None
    years = on.year - birth.year - ((on.month, on.day) < (birth.month, birth.day))
    return "90+" if anonymise and years >= 90 else years


def ct_windows(*texts):
    text = " ".join(t for t in texts if t).upper()
    windows = dict(HEAD_CT_WINDOWS if any(w in text for w in HEAD_WORDS) else BODY_CT_WINDOWS)
    if any(w in text for w in ANGIO_WORDS):
        windows.update(ANGIO_CT_WINDOW)
    return windows


def pick_evenly(total, count):
    if total <= 0 or count <= 0:
        return []
    if total <= count:
        return list(range(total))
    if count == 1:
        return [total // 2]
    return sorted({round(i * (total - 1) / (count - 1)) for i in range(count)})


def name_frames(frames):
    width = max(4, len(str(len(frames))))
    for entry in frames:
        suffix = f"_{entry['location']}" if "location" in entry else ""
        entry["file"] = f"{entry['index']:0{width}d}{suffix}.png"


def plan_frames(instances):
    """Order a series' frames anatomically when geometry allows, else by acquisition order.

    `instances` are expanded Orthanc instances (MainDicomTags + ID). Returns (frames, plane,
    ordering, slice_spacing_mm); each frame has index, file name, instance id/number, frame
    number and, for anatomical stacks, its LPS position and a location label such as "z-12.5"
    (prefixed with the phase, e.g. "t3_z-12.5", when a series holds several passes).
    """
    def instance_number(inst):
        n = first_number(inst["MainDicomTags"].get("InstanceNumber"))
        index = first_number(inst.get("IndexInSeries") or inst.get("Metadata", {}).get("IndexInSeries"))
        return (n if n is not None else math.inf, index or 0)

    def frame_count(inst):
        return max(1, int(first_number(inst["MainDicomTags"].get("NumberOfFrames")) or 1))

    orientations = [parse_numbers(i["MainDicomTags"].get("ImageOrientationPatient")) for i in instances]
    positions = [parse_numbers(i["MainDicomTags"].get("ImagePositionPatient")) for i in instances]
    groups = []
    for inst, o in zip(instances, orientations):
        o = o if o and len(o) == 6 else None
        for group in groups:
            if (o is None) == (group[0] is None) and (
                    o is None or max(abs(a - b) for a, b in zip(o, group[0])) < 1e-3):
                group[1].append(inst)
                break
        else:
            groups.append((o, [inst]))
    main = max(groups, key=lambda g: len(g[1]), default=(None, []))
    if len(groups) > 1 and main[0] and len(main[1]) >= 0.75 * len(instances):
        # A few odd-orientation images (e.g. a reference/localiser image) shouldn't stop the
        # rest of the series being ordered anatomically: put them first, labelled "ref".
        extras = [i for o, members in groups if members is not main[1] for i in members]
        frames, plane, ordering, spacing = plan_frames(main[1])
        ref_frames = plan_frames(extras)[0]
        for entry in ref_frames:
            entry.pop("position_mm", None)
            entry["location"] = f"ref-{entry['location']}" if "location" in entry else "ref"
        merged = ref_frames + frames
        for n, entry in enumerate(merged, 1):
            entry["index"] = n
        name_frames(merged)
        return merged, plane, ordering, spacing
    consistent = len(groups) == 1 and groups[0][0] is not None

    plane = axis = normal = None
    if consistent:
        row, col = orientations[0][:3], orientations[0][3:]
        normal = [row[1] * col[2] - row[2] * col[1], row[2] * col[0] - row[0] * col[2], row[0] * col[1] - row[1] * col[0]]
        axis = max(range(3), key=lambda i: abs(normal[i]))
        if normal[axis] < 0:
            normal = [-n for n in normal]
        plane = PLANE_BY_AXIS[axis] if abs(normal[axis]) > 0.9 else f"OBLIQUE-{PLANE_BY_AXIS[axis]}"

    stackable = (consistent and all(frame_count(i) == 1 for i in instances)
                 and all(p and len(p) == 3 for p in positions))
    projections = [sum(a * b for a, b in zip(p, normal)) for p in positions] if stackable else []
    # A stack needs unique positions; repeated ones mean several passes (phases/acquisitions),
    # which are ordered anatomically within each pass when a tag tells the passes apart.
    phases = None
    for key, prefix in ((None, ""), ("TemporalPositionIdentifier", "t"), ("AcquisitionNumber", "a")):
        if not stackable:
            break
        values = [first_number(i["MainDicomTags"].get(key)) if key else 0 for i in instances]
        if None in values:
            continue
        buckets = {}
        for i, value in enumerate(values):
            buckets.setdefault(value, []).append(i)
        if (key is None or len(buckets) > 1) and all(
                len({round(projections[i], 2) for i in members}) == len(members) for members in buckets.values()):
            phases = (prefix, values, buckets)
            break

    sign = 1 if axis == 1 else -1  # LPS: axial superior→inferior, sagittal left→right, coronal anterior→posterior
    if phases:
        prefix, values, buckets = phases
        order = [i for value in sorted(buckets) for i in sorted(
            buckets[value], key=lambda i: (sign * projections[i], instance_number(instances[i])))]
        ordering = "anatomical-by-phase" if prefix else "anatomical"
    else:
        order = sorted(range(len(instances)), key=lambda i: instance_number(instances[i]))
        ordering = "acquisition"

    frames = []
    for i in order:
        inst = instances[i]
        number = instance_number(inst)[0]
        for frame in range(frame_count(inst)):
            entry = {
                "index": len(frames) + 1,
                "instance_id": inst["ID"],
                "instance_number": int(number) if number != math.inf else None,
                "frame": frame,
                "frames_in_instance": frame_count(inst),
            }
            if phases:
                phase = f"{prefix}{int(values[i])}_" if prefix else ""
                entry["position_mm"] = [round(v, 2) for v in positions[i]]
                entry["location"] = f"{phase}{AXIS_NAMES[axis]}{positions[i][axis]:+.1f}"
            elif frame_count(inst) > 1:
                run = entry["instance_number"] if entry["instance_number"] is not None else i + 1
                entry["location"] = f"i{run}-f{frame + 1:03d}"
            frames.append(entry)
    name_frames(frames)

    spacing = None
    if phases:
        first_phase = phases[2][min(phases[2])]
        ordered = sorted(projections[i] for i in first_phase)
        diffs = sorted(b - a for a, b in zip(ordered, ordered[1:]))
        spacing = round(diffs[len(diffs) // 2], 3) if diffs else None
    return frames, plane, ordering, spacing


def order_description(ordering, plane):
    if ordering == "acquisition":
        return "acquisition order (InstanceNumber; multi-frame/cine frames in time order)"
    direction = {
        "AXIAL": "superior to inferior",
        "CORONAL": "anterior to posterior",
        "SAGITTAL": "patient left to patient right",
    }.get((plane or "").split("-")[-1], "along the stack normal")
    if ordering == "anatomical-by-phase":
        return f"grouped by phase (t = temporal position, a = acquisition number), then {direction}"
    return direction


# --- Pixel rendering -------------------------------------------------------------------------

def frame_attr(ds, frame, keyword, sequence=None):
    """Read an attribute from the top level, else from per-frame/shared functional groups."""
    if keyword in ds:
        return ds[keyword].value
    if not sequence:
        return None
    for groups_keyword, idx in (("PerFrameFunctionalGroupsSequence", frame), ("SharedFunctionalGroupsSequence", 0)):
        groups = ds.get(groups_keyword)
        if groups and idx < len(groups) and sequence in groups[idx] and len(groups[idx][sequence].value):
            item = groups[idx][sequence].value[0]
            if keyword in item:
                return item[keyword].value
    return None


def window_to_uint8(values, center, width):
    low = center - width / 2
    return np.clip((values - low) * (255.0 / max(width, 1e-6)), 0, 255).round().astype(np.uint8)


def stretch_to_uint8(values, low=None, high=None):
    values = values.astype(np.float32)
    low = float(values.min()) if low is None else low
    high = float(values.max()) if high is None else high
    return window_to_uint8(values, (low + high) / 2, max(high - low, 1e-6))


def auto_window(values):
    """1st–99th percentile, ignoring pixels at the extreme values (padding, shutters, saturation)."""
    floor, ceiling = float(values.min()), float(values.max())
    inner = values[(values > floor) & (values < ceiling)]
    low, high = (float(v) for v in np.percentile(inner if inner.size > values.size // 20 else values, [1, 99]))
    return (low, high) if high > low else (floor, max(ceiling, floor + 1))


def render_frame(ds, pixels, frame, windows, run_window=None):
    """Return ({rendering name: PIL image}, window used for non-CT greyscale or None).

    `run_window` is a precomputed (low, high) auto window shared by all frames of a cine run.
    """
    photometric = str(ds.get("PhotometricInterpretation", "MONOCHROME2")).upper()
    if photometric == "PALETTE COLOR":
        rgb = apply_color_lut(pixels, ds)
        return {"color": Image.fromarray(stretch_to_uint8(rgb, 0, 255 if rgb.dtype == np.uint8 else 65535), "RGB")}, None
    if pixels.ndim == 3:  # RGB; pydicom already converts YBR to RGB
        bits = int(ds.get("BitsStored", 8))
        return {"color": Image.fromarray(stretch_to_uint8(pixels, 0, 2 ** bits - 1), "RGB")}, None

    slope = first_number(frame_attr(ds, frame, "RescaleSlope", "PixelValueTransformationSequence")) or 1.0
    intercept = first_number(frame_attr(ds, frame, "RescaleIntercept", "PixelValueTransformationSequence")) or 0.0
    values = pixels.astype(np.float32) * slope + intercept
    rendered, used = {}, None
    if windows:
        for name, (center, width) in windows.items():
            rendered[name] = window_to_uint8(values, center, width)
    else:
        center = first_number(frame_attr(ds, frame, "WindowCenter", "FrameVOILUTSequence"))
        width = first_number(frame_attr(ds, frame, "WindowWidth", "FrameVOILUTSequence"))
        # A window spanning the whole stored range (common on XA) carries no display intent.
        full_range = width and width >= 0.9 * 2 ** int(ds.get("BitsStored", 16))
        if center is not None and width and width > 1 and not full_range:
            used = {"center": center, "width": width, "source": "dicom"}
            rendered["default"] = window_to_uint8(values, center, width)
        elif "VOILUTSequence" in ds:
            used = {"source": "dicom-voi-lut"}
            rendered["default"] = stretch_to_uint8(apply_voi_lut(pixels, ds))
        elif int(ds.get("BitsStored", 16)) <= 8 and slope == 1 and intercept == 0:
            used = {"source": "full-range"}
            rendered["default"] = stretch_to_uint8(values, 0, 255)
        else:
            low, high = run_window or auto_window(values)
            used = {"center": round((low + high) / 2, 2), "width": round(high - low, 2), "source": "auto-percentile"}
            rendered["default"] = stretch_to_uint8(values, low, high)
    invert = photometric == "MONOCHROME1"
    return {name: Image.fromarray(255 - img if invert else img, "L") for name, img in rendered.items()}, used


def resize_for_agent(image, max_size, spacing):
    """Resample anisotropic pixels to square and cap the long edge.

    `spacing` is DICOM PixelSpacing [row mm, column mm]. Returns (image, {"x": mm, "y": mm} or None).
    """
    width, height = image.size
    row_mm, col_mm = spacing if spacing else (None, None)
    target_w, target_h = float(width), float(height)
    if row_mm and col_mm and abs(row_mm - col_mm) > 1e-3:
        if col_mm > row_mm:
            target_w *= col_mm / row_mm
        else:
            target_h *= row_mm / col_mm
    scale = min(1.0, max_size / max(target_w, target_h)) if max_size else 1.0
    size = (max(1, round(target_w * scale)), max(1, round(target_h * scale)))
    if size != image.size:
        image = image.resize(size, Image.LANCZOS)
    if not (row_mm and col_mm):
        return image, None
    return image, {"x": round(col_mm * width / size[0], 4), "y": round(row_mm * height / size[1], 4)}


def contact_sheet(tiles):
    """Lay out (label, PIL image) tiles in a labelled square-ish grid."""
    columns = math.ceil(math.sqrt(len(tiles)))
    rows = math.ceil(len(tiles) / columns)
    sheet = Image.new("RGB", (columns * THUMB_SIZE, rows * THUMB_SIZE), "black")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.load_default(size=16)
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    for n, (label, tile) in enumerate(tiles):
        x, y = (n % columns) * THUMB_SIZE, (n // columns) * THUMB_SIZE
        sheet.paste(tile.convert("RGB"), (x + (THUMB_SIZE - tile.width) // 2, y + (THUMB_SIZE - tile.height) // 2))
        box = draw.textbbox((x + 4, y + 3), label, font=font)
        draw.rectangle((box[0] - 2, box[1] - 1, box[2] + 2, box[3] + 1), fill="black")
        draw.text((x + 4, y + 3), label, fill="yellow", font=font)
        draw.rectangle((x, y, x + THUMB_SIZE - 1, y + THUMB_SIZE - 1), outline=(70, 70, 70))
    return sheet


def series_details(ds, anonymise):
    details = {
        "slice_thickness_mm": first_number(frame_attr(ds, 0, "SliceThickness", "PixelMeasuresSequence")),
        "image_orientation_patient": parse_numbers(frame_attr(ds, 0, "ImageOrientationPatient", "PlaneOrientationSequence")),
        "original_size_px": [int(ds.get("Columns", 0)), int(ds.get("Rows", 0))],
        "photometric_interpretation": str(ds.get("PhotometricInterpretation", "")) or None,
        "image_type": [str(v) for v in ds.ImageType] if "ImageType" in ds else None,
        "protocol": str(ds.get("ProtocolName", "")) or None,
        "contrast_agent": str(ds.get("ContrastBolusAgent", "")) or None,
        "kvp": first_number(ds.get("KVP")),
        "convolution_kernel": str(ds.get("ConvolutionKernel", "")) or None,
        "burned_in_annotation": str(ds.get("BurnedInAnnotation", "")) or None,
    }
    if str(ds.get("Modality", "")) == "MR":
        details["mr_parameters"] = {k: str(ds.get(k)) for k in (
            "ScanningSequence", "SequenceVariant", "SequenceName", "RepetitionTime", "EchoTime",
            "InversionTime", "FlipAngle", "MagneticFieldStrength") if ds.get(k) not in (None, "")}
    if not anonymise:
        details["series_date"] = str(ds.get("SeriesDate", "")) or None
        details["series_time"] = str(ds.get("SeriesTime", "")) or None
    return {k: v for k, v in details.items() if v not in (None, [], {})}


# --- Export ----------------------------------------------------------------------------------

def compact_json(value, depth=0):
    """Indented JSON that keeps short values and each element of a list of objects on one line."""
    inline = json.dumps(value, ensure_ascii=False)
    if not isinstance(value, (dict, list)) or len(inline) <= 100:
        return inline
    pad, end = "  " * (depth + 1), "  " * depth
    if isinstance(value, dict):
        items = [f"{pad}{json.dumps(k)}: {compact_json(v, depth + 1)}" for k, v in value.items()]
        return "{\n" + ",\n".join(items) + f"\n{end}}}"
    if all(isinstance(v, dict) for v in value):
        items = [pad + json.dumps(v, ensure_ascii=False) for v in value]
    else:
        items = [pad + compact_json(v, depth + 1) for v in value]
    return "[\n" + ",\n".join(items) + f"\n{end}]"


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(compact_json(data) + "\n")


class Exporter:
    def __init__(self, orthanc, out, anonymise=True, max_size=1024, overview_tiles=25, ct_window_override=None, jobs=4):
        self.orthanc = orthanc
        self.out = out
        self.anonymise = anonymise
        self.max_size = max_size
        self.overview_tiles = overview_tiles
        self.ct_window_override = ct_window_override
        self.jobs = jobs
        self.print_lock = threading.Lock()

    def log(self, message):
        with self.print_lock:
            print(message, file=sys.stderr, flush=True)

    def run(self, series_ids):
        series = {sid: self.orthanc.get(f"/series/{sid}") for sid in dict.fromkeys(series_ids)}
        studies = {sid: self.orthanc.get(f"/studies/{sid}") for sid in dict.fromkeys(s["ParentStudy"] for s in series.values())}
        patients = {pid: self.orthanc.get(f"/patients/{pid}") for pid in dict.fromkeys(s["ParentPatient"] for s in studies.values())}

        def study_key(study):
            tags = study["MainDicomTags"]
            return (tags.get("StudyDate") or "99999999", tags.get("StudyTime") or "", study["ID"])

        def patient_key(pid):
            return min(study_key(s) for s in studies.values() if s["ParentPatient"] == pid)

        progress = {"done": 0, "total": len(series)}
        manifest_patients = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.jobs) as pool:
            self.pool = pool
            for p_index, pid in enumerate(sorted(patients, key=patient_key), 1):
                p_studies = sorted((s for s in studies.values() if s["ParentPatient"] == pid), key=study_key)
                manifest_patients.append(self.export_patient(p_index, patients[pid], p_studies, series, progress))

        manifest = {
            "generator": "scripts/dicom-export/export-png-from-dicom-server.py",
            "exported_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "anonymised": self.anonymise,
            "max_image_size_px": self.max_size,
            "patients": manifest_patients,
        }
        write_json(self.out / "manifest.json", manifest)
        (self.out / "README.md").write_text(render_readme(manifest))
        return manifest

    def export_patient(self, p_index, patient, p_studies, series, progress):
        tags = patient["MainDicomTags"]
        label = f"P{p_index:02d}"
        folder = label if self.anonymise else f"{label}_{slug(tags.get('PatientID'), 24)}"
        birth = parse_date(tags.get("PatientBirthDate"))
        dates = [parse_date(s["MainDicomTags"].get("StudyDate")) for s in p_studies]
        first_date = min((d for d in dates if d), default=None)
        info = {"label": label, "folder": folder, "sex": tags.get("PatientSex") or None}
        if not self.anonymise:
            info.update(patient_id=tags.get("PatientID"), name=tags.get("PatientName"),
                        birth_date=tags.get("PatientBirthDate"), orthanc_id=patient["ID"])
        info["studies"] = []
        for s_index, (study, date) in enumerate(zip(p_studies, dates), 1):
            info["studies"].append(self.export_study(folder, s_index, study, date, first_date, birth, series, progress))
        write_json(self.out / folder / "patient.json", {k: v for k, v in info.items() if k != "studies"} | {
            "studies": [{"folder": s["folder"], "description": s["description"]} for s in info["studies"]],
        })
        return info

    def export_study(self, p_folder, s_index, study, date, first_date, birth, series, progress):
        tags = study["MainDicomTags"]
        description = (tags.get("StudyDescription") or "").strip() or None

        def series_key(s):
            number = first_number(s["MainDicomTags"].get("SeriesNumber"))
            return (math.inf if number is None else number, s["MainDicomTags"].get("SeriesTime") or "")

        study_series = sorted((series[s] for s in study["Series"] if s in series), key=series_key)
        modalities = sorted({s["MainDicomTags"].get("Modality", "") for s in study_series} - {""})
        days = (date - first_date).days if date and first_date else None
        if self.anonymise:
            when = f"day{days:04d}" if days is not None else "nodate"
        else:
            when = date.isoformat() if date else "nodate"
        folder = f"S{s_index:02d}_{when}_{slug(description or '-'.join(modalities))}"
        study_dir = self.out / p_folder / folder
        info = {
            "folder": f"{p_folder}/{folder}",
            "description": description,
            "modalities": modalities,
            "patient_age_years": age_years(birth, date, self.anonymise),
        }
        if self.anonymise:
            info["days_since_first_study"] = days
        else:
            info.update(date=date.isoformat() if date else None, time=tags.get("StudyTime"),
                        accession_number=tags.get("AccessionNumber"), institution=tags.get("InstitutionName"),
                        study_instance_uid=tags.get("StudyInstanceUID"), orthanc_id=study["ID"])
        info["series"], info["skipped_series"] = [], []
        used_names = set()
        for se in study_series:
            progress["done"] += 1
            summary = self.export_series(se, study, study_dir, used_names, f"[{progress['done']}/{progress['total']}]")
            (info["series"] if summary.get("images") else info["skipped_series"]).append(summary)
        write_json(study_dir / "study.json", info)
        return info

    def export_series(self, se, study, study_dir, used_names, progress):
        tags = se["MainDicomTags"]
        modality = (tags.get("Modality") or "OT").upper()
        description = (tags.get("SeriesDescription") or "").strip() or None
        number = first_number(tags.get("SeriesNumber"))
        name = f"SE{int(number):03d}" if number is not None and number >= 0 else "SE"
        name = f"{name}_{modality}_{slug(description or modality)}"
        folder, n = name, 2
        while folder in used_names:
            folder, n = f"{name}_{n}", n + 1
        used_names.add(folder)
        summary = {
            "folder": folder,
            "series_number": int(number) if number is not None else None,
            "modality": modality,
            "description": description,
            "body_part": tags.get("BodyPartExamined") or None,
        }
        if not self.anonymise:
            summary.update(series_instance_uid=tags.get("SeriesInstanceUID"), orthanc_id=se["ID"])
        if modality in NON_IMAGE_MODALITIES:
            summary["reason"] = f"non-image modality {modality}"
            self.log(f"{progress} skip {folder} ({summary['reason']})")
            return summary

        instances, without_pixels = self.orthanc.series_instances(se["ID"])
        if not instances:
            summary["reason"] = "no instances with pixel data"
            self.log(f"{progress} skip {folder} ({summary['reason']})")
            return summary
        frames, plane, ordering, spacing = plan_frames(instances)
        windows = None
        if modality == "CT":
            windows = self.ct_window_override or ct_windows(
                tags.get("BodyPartExamined"), description, tags.get("ProtocolName"), study["MainDicomTags"].get("StudyDescription"))
        series_dir = study_dir / folder
        series_dir.mkdir(parents=True, exist_ok=True)
        overview = set(pick_evenly(len(frames), self.overview_tiles))

        by_instance = {}
        for entry in frames:
            by_instance.setdefault(entry["instance_id"], []).append(entry)
        futures = [self.pool.submit(self.export_instance, entries, series_dir, windows, overview) for entries in by_instance.values()]
        images, thumbs, errors, details = [], {}, [], None
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            images += result["images"]
            thumbs.update(result["thumbs"])
            errors += result["errors"]
            if result["details"] and (details is None or result["details"][0] < details[0]):
                details = result["details"]
        images.sort(key=lambda e: e["index"])

        if not images:
            if not any(series_dir.iterdir()):
                series_dir.rmdir()
            summary["reason"] = "no decodable pixel data" + (f" ({errors[0]})" if errors else "")
            self.log(f"{progress} skip {folder} ({summary['reason']})")
            return summary

        names = {r for e in images for r in e["renderings"]}
        renderings = [r for r in windows if r in names] if windows else []
        renderings += sorted(names - set(renderings))
        flat = names <= FLAT_RENDERINGS
        overview_files = {}
        for rendering in renderings:
            tiles = [(label, imgs[rendering]) for _, (label, imgs) in sorted(thumbs.items()) if rendering in imgs]
            if tiles:
                overview_files[rendering] = "overview.png" if len(renderings) == 1 else f"overview_{rendering}.png"
                contact_sheet(tiles).save(series_dir / overview_files[rendering])
        for entry in images:
            del entry["renderings"]

        summary.update({
            "images": len(images),
            "plane": plane,
            "ordering": ordering,
            "order": order_description(ordering, plane),
            "slice_spacing_mm": spacing,
            "renderings": {
                r: {"folder": "." if flat else r, "overview": overview_files.get(r)}
                | ({"center": windows[r][0], "width": windows[r][1]} if windows and r in windows else {})
                for r in renderings
            },
        })
        if details:
            summary.update(details[1])
        if without_pixels:
            summary["instances_without_pixel_data"] = without_pixels
        write_json(series_dir / "series.json", summary | ({"errors": errors} if errors else {}) | {"image_list": images})
        self.log(f"{progress} {folder}: {len(images)} images, {plane or 'no plane'}, {', '.join(renderings)}"
                 + (f" ({len(errors)} errors)" if errors else "")
                 + (f" — WARNING: {without_pixels} more have no pixel data on the server" if without_pixels else ""))
        return summary

    def export_instance(self, entries, series_dir, windows, overview):
        result = {"images": [], "thumbs": {}, "errors": [], "details": None}
        what = f"instance {entries[0]['instance_number']}"
        try:
            ds = pydicom.dcmread(io.BytesIO(self.orthanc.instance_file(entries[0]["instance_id"])))
            if "PixelData" not in ds:
                result["errors"].append(f"{what}: no pixel data")
                return result
            pixels = ds.pixel_array
        except Exception as exc:  # one bad instance must not abort the export
            result["errors"].append(f"{what}: {exc}")
            return result

        stack = pixels if int(ds.get("NumberOfFrames", 1) or 1) > 1 else pixels[np.newaxis]
        result["details"] = (entries[0]["index"], series_details(ds, self.anonymise))
        run_window = None
        if not windows and stack.ndim == 3 and len(stack) > 1:
            slope = first_number(frame_attr(ds, 0, "RescaleSlope", "PixelValueTransformationSequence")) or 1.0
            intercept = first_number(frame_attr(ds, 0, "RescaleIntercept", "PixelValueTransformationSequence")) or 0.0
            run_window = auto_window(stack[::max(1, len(stack) // 16)].astype(np.float32) * slope + intercept)
        for entry in entries:
            try:
                self.export_frame(ds, stack, entry, series_dir, windows, overview, result, run_window)
            except Exception as exc:
                result["errors"].append(f"{what} frame {entry['frame'] + 1}: {exc}")
        return result

    def export_frame(self, ds, stack, entry, series_dir, windows, overview, result, run_window=None):
        frame = entry["frame"]
        if frame >= len(stack):
            raise ExportError("frame missing from pixel data")
        rendered, used = render_frame(ds, stack[frame], frame, windows, run_window)
        spacing = parse_numbers(frame_attr(ds, frame, "PixelSpacing", "PixelMeasuresSequence")) \
            or parse_numbers(ds.get("ImagerPixelSpacing"))
        image = {k: v for k, v in entry.items() if k not in ("instance_id", "frames_in_instance", "frame")}
        if entry["frames_in_instance"] > 1:
            image["frame_number"] = frame + 1
        if "position_mm" not in image:
            position = parse_numbers(frame_attr(ds, frame, "ImagePositionPatient", "PlanePositionSequence"))
            if position and len(position) == 3:
                image["position_mm"] = [round(v, 2) for v in position]
        thumbs = {}
        for name, img in rendered.items():
            img, out_spacing = resize_for_agent(img, self.max_size, spacing[:2] if spacing and len(spacing) >= 2 else None)
            target = series_dir / entry["file"] if name in FLAT_RENDERINGS else series_dir / name / entry["file"]
            target.parent.mkdir(exist_ok=True)
            img.save(target)
            image["size_px"] = list(img.size)
            image["pixel_spacing_mm"] = out_spacing
            if entry["index"] - 1 in overview:
                thumb = img.copy()
                thumb.thumbnail((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
                thumbs[name] = thumb
        if used:
            image["window"] = used
        image["renderings"] = list(rendered)
        result["images"].append(image)
        if thumbs:
            label = f"#{entry['index']}" + (f" {entry['location']}" if "location" in entry else "")
            result["thumbs"][entry["index"]] = (label, thumbs)


def render_readme(manifest):
    lines = [
        "# DICOM image export",
        "",
        f"Exported {manifest['exported_at']} from Orthanc by `{manifest['generator']}`. "
        f"Anonymised: **{'yes' if manifest['anonymised'] else 'no'}**.",
        "",
        "## How to read this export",
        "",
        "1. Read this file first; `manifest.json` is the same index in machine-readable form.",
        "2. Folders are `P##` patient → `S##` study (chronological) → `SE###` series "
        "(DICOM series number, modality, description), each with a `patient.json`, `study.json` or `series.json`.",
        "3. In a series, look at the overview contact sheet (`overview*.png`) first: evenly spaced images labelled "
        "`#<image number> <location>`. Then open the individual images you need by number.",
        "4. Images are 8-bit PNGs, already windowed for display. CT is rendered once per window into sub-folders "
        "(`brain/`, `bone/`, `soft-tissue/`, `lung/`, `angio/`) with identical file names, so `bone/0042_z+31.0.png` "
        "is the same slice as `brain/0042_z+31.0.png`. Other series have one rendering directly in the series folder.",
        "5. `series.json` describes the series (plane, slice thickness/spacing, windows, MR parameters) and its "
        "`image_list` has one line per image: file name (within each rendering folder), instance number, frame, "
        "patient position and pixel spacing.",
        "",
        "## Conventions",
        "",
        "- Image numbers follow anatomy when a series is a consistent stack: axial superior→inferior, coronal "
        "anterior→posterior, sagittal patient left→right. Series with several passes over the same positions "
        "(dynamic/multi-phase) are grouped by phase first, shown as a prefix: `t3_` = temporal position 3, "
        "`a2_` = acquisition 2. Images in a different orientation from the rest of the series (e.g. a "
        "localiser showing slice positions) come first, named with a `ref` prefix. Otherwise (radiographs, cine, localisers) "
        "they follow acquisition order. Multi-frame/cine images are named `<number>_i<instance>-f<frame>.png`, "
        "with frames in time order, so each `i<instance>` is one run.",
        "- Locations such as `z-120.5` are DICOM patient coordinates in mm (+x patient left, +y posterior, "
        "+z superior) along the stack axis.",
        "- Pixels are displayed as stored: standard radiological convention, so on axial and coronal images the "
        "patient's right is on the image's left.",
        "- `pixel_spacing_mm` is for the exported PNG (after resizing): distance in mm = pixels × spacing. "
        "For radiographs it may be detector spacing, uncorrected for magnification.",
        f"- The long edge is capped at {manifest['max_image_size_px'] or 'no'} px and anisotropic pixels are resampled to square.",
        "- Anonymisation does not remove text burned into pixels (ultrasound, secondary captures, dose screens).",
        "- \"+N missing\" means the server stored N images of that series without pixel data, so they could not be "
        "exported: expect gaps in slice positions (compare `position_mm`/locations) and don't assume missing anatomy is normal.",
        "",
        "## Contents",
    ]
    for patient in manifest["patients"]:
        lines += ["", f"### {patient['folder']}" + (f" (sex {patient['sex']})" if patient.get("sex") else "")]
        for study in patient["studies"]:
            when = study.get("date") or (f"day {study['days_since_first_study']}"
                                         if study.get("days_since_first_study") is not None else "date unknown")
            age = f", age {study['patient_age_years']}" if study.get("patient_age_years") is not None else ""
            lines += ["", f"#### `{study['folder']}`", "",
                      f"{study.get('description') or 'No description'} ({', '.join(study['modalities'])}; {when}{age})", ""]
            if study["series"]:
                lines += ["| Series | Description | Plane | Images | Renderings | Overview |", "|---|---|---|---|---|---|"]
                for se in study["series"]:
                    overviews = ", ".join(f"`{r['overview']}`" for r in se["renderings"].values() if r.get("overview"))
                    description = (se.get("description") or "").replace("|", "/")
                    missing = se.get("instances_without_pixel_data")
                    count = f"{se['images']} (+{missing} missing)" if missing else se["images"]
                    lines.append(f"| `{se['folder']}` | {description} | {se.get('plane') or '-'} | {count} | "
                                 f"{', '.join(se['renderings'])} | {overviews} |")
            if study["skipped_series"]:
                lines += ["", "Skipped: " + "; ".join(f"`{s['folder']}` ({s['reason']})" for s in study["skipped_series"])]
    return "\n".join(lines) + "\n"


def parse_window(text):
    match = re.fullmatch(r"([A-Za-z0-9_-]+)=(-?\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)", text)
    if not match:
        raise argparse.ArgumentTypeError("expected NAME=CENTER/WIDTH, e.g. brain=40/80")
    return match[1], (float(match[2]), float(match[3]))


def output_problem(path):
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        return f"Output folder {path} exists and is not empty."
    return None


def parse_output(text):
    """Folder typed in the export dialog -> (path, None) or (None, problem)."""
    text = text.strip()
    if not text:
        return None, "Enter an output folder."
    if "\\" in text and os.sep == "/":
        return None, f"Use / to separate folders, e.g. {text.replace(chr(92), '/')}"
    try:
        path = Path(text).expanduser()
    except RuntimeError:
        return None, f"Can't find the home folder in {text}; use ~/ or a full path."
    problem = output_problem(path)
    return (None, problem) if problem else (path, None)


def free_output(path):
    candidate, n = path, 2
    while output_problem(candidate):
        candidate, n = path.with_name(f"{path.name}-{n}"), n + 1
    return candidate


def browser_app(catalog, out, anonymise, history_file, page_size=20, search=""):
    """Interactive Textual browser; its run() returns {"items", "out", "anonymise"} to export, or None."""
    from textual import work
    from textual.app import App
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical
    from textual.screen import ModalScreen
    from textual.widgets import Button, Checkbox, DataTable, Footer, Header, Input, Label, ListItem, ListView, Static

    url = catalog.orthanc.url

    class ExportScreen(ModalScreen):
        BINDINGS = [Binding("escape", "dismiss", "Cancel")]
        DEFAULT_CSS = """
        ExportScreen { align: center middle; }
        #dialog { width: 80; height: auto; padding: 1 2; border: thick $primary; background: $surface; }
        #dialog Input, #dialog Checkbox { margin: 1 0 0 0; }
        #error { color: $error; height: auto; }
        #buttons { height: auto; margin-top: 1; }
        #buttons Button { margin-right: 2; }
        """

        def __init__(self, summary):
            super().__init__()
            self.summary = summary

        def compose(self):
            with Vertical(id="dialog"):
                yield Label(f"[b]Export {self.summary}[/b]")
                yield Label("Output folder (created; must be absent or empty):")
                yield Input(str(free_output(out)), id="out")
                yield Checkbox("Anonymise (remove names, IDs, UIDs and dates)", anonymise, id="anon")
                yield Label("", id="error")
                with Horizontal(id="buttons"):
                    yield Button("Export", variant="primary", id="go")
                    yield Button("Cancel", id="cancel")

        def on_button_pressed(self, event):
            if event.button.id == "cancel":
                self.dismiss(None)
            else:
                self.submit()

        def on_input_submitted(self, event):
            self.submit()

        def submit(self):
            path, problem = parse_output(self.query_one("#out", Input).value)
            if problem:
                self.query_one("#error", Label).update(problem)
            else:
                self.dismiss((path, self.query_one("#anon", Checkbox).value))

    class Browser(App):
        TITLE = "Orthanc export"
        SUB_TITLE = url
        CSS = """
        #search { margin: 0 1; }
        #crumbs { padding: 0 1; text-style: bold; color: $accent; }
        #status { padding: 0 1; color: $text-muted; }
        #main { width: 3fr; }
        #side { width: 1fr; min-width: 34; border-left: solid $primary; }
        .title { padding: 0 1; text-style: bold; background: $boost; }
        #selection, #recent { height: 1fr; }
        """
        BINDINGS = [
            Binding("slash", "focus_search", "Search"),
            Binding("space", "toggle", "Select"),
            Binding("a", "toggle_page", "Select page"),
            Binding("escape", "back", "Back"),
            Binding("n", "page(1)", "Next page"),
            Binding("p", "page(-1)", "Prev page"),
            Binding("t", "switch_list", "Patients/Studies"),
            Binding("c", "clear", "Clear selection"),
            Binding("x", "export", "Export"),
            Binding("q", "quit", "Quit"),
        ]

        def __init__(self):
            super().__init__()
            self.view = {"kind": "studies", "search": search, "page": 0, "parent": None, "label": None}
            self.stack = []
            self.rows = {}
            self.total = 0
            self.selection = {}  # (level, id) -> label, in selection order

        def compose(self):
            yield Header()
            yield Input(search, placeholder=f"Search — {SEARCH_HELP}", id="search")
            with Horizontal():
                with Vertical(id="main"):
                    yield Static(id="crumbs")
                    yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
                    yield Static(id="status")
                with Vertical(id="side"):
                    yield Static("Selection", id="sel-title", classes="title")
                    yield ListView(id="selection")
                    yield Static("Recent exports (Enter loads)", classes="title")
                    yield ListView(id="recent")
            yield Footer()

        def on_mount(self):
            self.refresh_recent()
            self.load()
            self.query_one("#table").focus()

        # Loading and display

        @work(thread=True, exclusive=True, group="load")
        def load(self):
            view = dict(self.view)
            self.call_from_thread(self.query_one("#status", Static).update, "Loading…")
            try:
                if view["kind"] == "series":
                    rows = catalog.series(view["parent"])
                    total = len(rows)
                elif view["kind"] == "patients":
                    rows, total = catalog.patients(view["search"], view["page"], page_size)
                else:
                    rows, total = catalog.studies(view["search"], view["page"], page_size, view["parent"])
            except (ExportError, ValueError) as exc:
                self.call_from_thread(self.show_error, str(exc))
                return
            self.call_from_thread(self.show_rows, view, rows, total)

        def show_error(self, message):
            self.query_one("#status", Static).update(f"[red]{message}[/red]")
            self.notify(message, severity="error")

        def show_rows(self, view, rows, total):
            if view != self.view:
                return
            table = self.query_one("#table", DataTable)
            table.clear(columns=True)
            table.add_column("✓", key="sel", width=1)
            for title, _ in COLUMNS[view["kind"]]:
                table.add_column(title, key=title)
            self.rows = {}
            for row in rows:
                if view["kind"] == "series":
                    row["study_label"] = view["label"]
                self.rows[row["id"]] = row
                table.add_row(self.mark(row), *(self.cell(title, get(row)) for title, get in COLUMNS[view["kind"]]),
                              key=row["id"])
            self.total = total
            kind = view["kind"]
            crumbs = {"patients": "Patients", "studies": "Studies", "series": "Series"}[kind]
            if view["label"]:
                crumbs += f" of {view['label']}"
            if view["search"]:
                crumbs += f" matching “{view['search']}”"
            self.query_one("#crumbs", Static).update(crumbs)
            self.update_status()

        @staticmethod
        def cell(title, value):
            text = str(value)
            limit = {"Patient": 30, "Patient ID": 20, "Accession": 20, "Description": 40}.get(title)
            return text[:limit - 1] + "…" if limit and len(text) > limit else text

        def mark(self, row):
            return "✓" if (row["level"], row["id"]) in self.selection else ""

        def update_status(self):
            if self.view["kind"] == "series":
                position = f"{self.total} series"
            else:
                start = self.view["page"] * page_size
                pages = max(1, -(-self.total // page_size))
                shown = f"{start + 1}–{start + len(self.rows)}" if self.rows else "none"
                position = f"{shown} of {self.total} · page {self.view['page'] + 1}/{pages}"
            hint = "Enter opens" if self.view["kind"] != "series" else "Esc goes back"
            self.query_one("#status", Static).update(f"{position} · {len(self.selection)} selected · {hint}")

        def refresh_selection(self):
            view = self.query_one("#selection", ListView)
            view.clear()
            for key, label in self.selection.items():
                item = ListItem(Label(label))
                item.selection_key = key
                view.append(item)
            self.query_one("#sel-title", Static).update(
                f"Selection ({len(self.selection)}) — Del removes" if self.selection else "Selection (empty)")
            table = self.query_one("#table", DataTable)
            for row_id, row in self.rows.items():
                table.update_cell(row_id, "sel", self.mark(row))
            self.update_status()

        def refresh_recent(self):
            view = self.query_one("#recent", ListView)
            view.clear()
            for entry in load_history(history_file, url):
                item = ListItem(Label(history_summary(entry)))
                item.entry = entry
                view.append(item)
            view.index = 0 if view.children else None

        # Navigation

        def current_row(self):
            table = self.query_one("#table", DataTable)
            if not self.rows or table.cursor_row is None:
                return None
            key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
            return self.rows.get(key.value)

        def go(self, **changes):
            self.stack.append(self.view)
            self.view = dict(self.view, page=0, **changes)
            self.load()
            self.query_one("#table").focus()

        def on_data_table_row_selected(self, event):
            row = self.rows.get(event.row_key.value)
            if row and row["level"] == "patient":
                self.go(kind="studies", search="", parent=row["id"], label=row_label(row, kind=False))
            elif row and row["level"] == "study":
                self.go(kind="series", search="", parent=row["id"], label=row_label(row, kind=False))

        def on_input_submitted(self, event):
            if event.input.id != "search":
                return
            kind = "studies" if self.view["kind"] == "series" else self.view["kind"]
            parent = self.view["parent"] if self.view["kind"] == "studies" else None
            label = self.view["label"] if parent else None
            self.go(kind=kind, search=event.value.strip(), parent=parent, label=label)

        def on_list_view_selected(self, event):
            if event.list_view.id == "recent":
                self.load_recent(event.item.entry)

        def action_focus_search(self):
            self.query_one("#search", Input).focus()

        def action_back(self):
            if self.focused is self.query_one("#search"):
                self.query_one("#table").focus()
            elif self.stack:
                self.view = self.stack.pop()
                self.query_one("#search", Input).value = self.view["search"]
                self.load()

        def action_page(self, step):
            pages = max(1, -(-self.total // page_size))
            page = self.view["page"] + step
            if self.view["kind"] != "series" and 0 <= page < pages:
                self.view = dict(self.view, page=page)
                self.load()

        def action_switch_list(self):
            self.stack.clear()
            kind = "patients" if self.view["kind"] != "patients" else "studies"
            self.view = {"kind": kind, "search": "", "page": 0, "parent": None, "label": None}
            self.query_one("#search", Input).value = ""
            self.load()
            self.query_one("#table").focus()

        # Selection

        def action_toggle(self):
            if self.focused is self.query_one("#selection"):
                self.remove_highlighted()
                return
            row = self.current_row()
            if row:
                key = (row["level"], row["id"])
                if key in self.selection:
                    del self.selection[key]
                else:
                    self.selection[key] = row_label(row)
                self.refresh_selection()
                self.query_one("#table", DataTable).action_cursor_down()

        def action_toggle_page(self):
            keys = {(r["level"], r["id"]): r for r in self.rows.values()}
            if all(k in self.selection for k in keys):
                for k in keys:
                    del self.selection[k]
            else:
                for k, row in keys.items():
                    self.selection.setdefault(k, row_label(row))
            self.refresh_selection()

        def action_clear(self):
            self.selection.clear()
            self.refresh_selection()

        def remove_highlighted(self):
            item = self.query_one("#selection", ListView).highlighted_child
            if item is not None:
                self.selection.pop(item.selection_key, None)
                self.refresh_selection()

        def on_key(self, event):
            if event.key in ("delete", "backspace") and self.focused is self.query_one("#selection"):
                self.remove_highlighted()
                event.stop()

        @work(thread=True, exclusive=True, group="recent")
        def load_recent(self, entry):
            selection, missing = {}, 0
            for item in entry["items"]:
                row = catalog.describe(item["level"], item["id"])
                if row is None:
                    missing += 1
                else:
                    selection[(item["level"], item["id"])] = row_label(row)
            self.call_from_thread(self.apply_recent, selection, missing)

        def apply_recent(self, selection, missing):
            self.selection = selection
            self.refresh_selection()
            note = f"; {missing} no longer in Orthanc" if missing else ""
            self.notify(f"Loaded {len(selection)} item(s) from a recent export{note}.")

        # Export

        def action_export(self):
            if not self.selection:
                self.notify("Select something first (Space selects the highlighted row).", severity="warning")
                return
            summary = selection_summary(level for level, _ in self.selection)

            def done(result):
                if result:
                    path, anon = result
                    self.exit({"items": list(self.selection), "out": path, "anonymise": anon})

            self.push_screen(ExportScreen(summary), done)

    return Browser()


def print_listing(catalog, args):
    page = max(1, args.page) - 1
    parents = []
    for target in args.targets:
        level = "patient" if args.list == "studies" else "study"
        parents += [orthanc_id for _, orthanc_id in resolve_target(catalog.orthanc, target, level)]
    if args.list == "series":
        if not parents:
            raise ExportError("--list series needs a study: pass its Orthanc ID, StudyInstanceUID or accession number")
        rows = [r for study in dict.fromkeys(parents) for r in catalog.series(study)]
        total, page, page_size = len(rows), 0, max(1, len(rows))
    elif args.list == "patients":
        page_size = args.page_size
        rows, total = catalog.patients(args.search, page, page_size)
    else:
        if len(parents) > 1:
            raise ExportError("--list studies takes at most one patient")
        page_size = args.page_size
        rows, total = catalog.studies(args.search, page, page_size, parents[0] if parents else None)
    if args.json:
        print(json.dumps({"kind": args.list, "search": args.search, "page": page + 1, "page_size": page_size,
                          "total": total, "rows": rows}, indent=1))
        return
    pages = max(1, -(-total // page_size))
    shown = f"{page * page_size + 1}–{page * page_size + len(rows)}" if rows else "none"
    print(f"{args.list.capitalize()} {shown} of {total} (page {page + 1}/{pages})")
    if rows:
        print(format_table(args.list, rows, page * page_size + 1))


def print_recent(catalog, entries):
    if not entries:
        print("No recent exports for this Orthanc server.")
    for n, entry in enumerate(entries, 1):
        print(f"{n:>2}  {entry['when'][:16].replace('T', ' ')}  {selection_summary(i['level'] for i in entry['items'])}"
              f" → {entry['out']}")
        for item in entry["items"]:
            row = catalog.describe(item["level"], item["id"])
            missing = f"{item['level']} {item['id']} (no longer in Orthanc)"
            print(f"      {row_label(row) if row else missing}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("targets", nargs="*",
                        help="Orthanc ID, PatientID, Study/Series/SOP Instance UID or accession number; "
                             "omit to browse the server interactively")
    parser.add_argument("--level", choices=("auto",) + LEVELS, default="auto",
                        help="what the targets refer to (default: auto-detect)")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"Orthanc base URL (default: $ORTHANC_URL or {DEFAULT_URL})")
    parser.add_argument("-o", "--out", type=Path, default=Path("dicom-export"),
                        help="output folder; must be absent or empty (default: ./dicom-export)")
    parser.add_argument("--no-anonymise", dest="anonymise", action="store_false",
                        help="keep names, IDs, UIDs and real dates in folder names and JSON")
    parser.add_argument("--max-size", type=int, default=1024, help="cap on the PNG long edge in px; 0 = none (default: 1024)")
    parser.add_argument("--overview-tiles", type=int, default=25, help="images per overview contact sheet; 0 = none (default: 25)")
    parser.add_argument("--window", dest="windows", type=parse_window, action="append", metavar="NAME=CENTER/WIDTH",
                        help="CT window replacing the automatic set (repeatable), e.g. --window brain=40/80")
    parser.add_argument("--jobs", type=int, default=4, help="parallel instance downloads (default: 4)")
    browse = parser.add_argument_group("listing and recent selections")
    browse.add_argument("--list", choices=("studies", "patients", "series"),
                        help="print one page of studies (of the patient given as target, if any), patients, "
                             "or the series of the study given as target, then exit")
    browse.add_argument("--search", default="", help=f"filter for --list and the browser: {SEARCH_HELP}")
    browse.add_argument("--page", type=int, default=1, help="page number for --list (default: 1)")
    browse.add_argument("--page-size", type=int, default=20, help="rows per page (default: 20)")
    browse.add_argument("--json", action="store_true", help="print --list output as JSON")
    browse.add_argument("--recent", type=int, nargs="?", const=0, metavar="N",
                        help="list recent export selections, or with N re-export recent selection N")
    args = parser.parse_args(argv)
    args.page_size = max(1, args.page_size)

    orthanc = Orthanc(args.url)
    catalog = Catalog(orthanc)
    history_file = history_path()
    try:
        if args.list:
            print_listing(catalog, args)
            return
        recent = load_history(history_file, args.url) if args.recent is not None else []
        if args.recent == 0:
            print_recent(catalog, recent)
            return
        if IMPORT_ERROR is not None:
            parser.exit(2, f"Missing Python package ({IMPORT_ERROR.name}). Run with `uv run {sys.argv[0]} ...` "
                           "or `pip install pydicom numpy pillow textual`.\n")
        items = []
        if args.recent:
            if args.recent > len(recent):
                parser.exit(2, f"No recent selection {args.recent}; there are {len(recent)} (see --recent).\n")
            items = [(i["level"], i["id"]) for i in recent[args.recent - 1]["items"]]
        for target in args.targets:
            items += resolve_target(orthanc, target, args.level)
        out, anonymise = args.out, args.anonymise
        if not items:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                parser.error("give targets to export, or run in a terminal to browse the server")
            try:
                import textual  # noqa: F401
            except ImportError:
                parser.exit(2, f"The browser needs Textual. Run with `uv run {sys.argv[0]}` or `pip install textual`.\n")
            chosen = browser_app(catalog, out, anonymise, history_file, args.page_size, args.search).run()
            if not chosen:
                return
            items, out, anonymise = chosen["items"], chosen["out"], chosen["anonymise"]
        problem = output_problem(out)
        if problem:
            parser.exit(2, problem + "\n")
        series_ids = [s for level, orthanc_id in dict.fromkeys(items) for s in expand_to_series(orthanc, level, orthanc_id)]
        exporter = Exporter(orthanc, out, anonymise, args.max_size, args.overview_tiles,
                            dict(args.windows) if args.windows else None, max(1, args.jobs))
        manifest = exporter.run(series_ids)
        record_history(history_file, items, out, args.url)
    except (ExportError, ValueError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    exported = [se for p in manifest["patients"] for s in p["studies"] for se in s["series"]]
    print(f"Exported {sum(se['images'] for se in exported)} images in {len(exported)} series to {out}/ (start with README.md)", flush=True)
    missing = [se for se in exported if se.get("instances_without_pixel_data")]
    if missing:
        print(f"WARNING: {sum(se['instances_without_pixel_data'] for se in missing)} images in {len(missing)} series have "
              "no pixel data on the Orthanc server and were not exported (see README.md).", file=sys.stderr)


if __name__ == "__main__":
    main()
