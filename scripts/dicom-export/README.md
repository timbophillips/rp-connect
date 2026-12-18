# 🤖 Export Orthanc images for an AI agent

`export-png-from-dicom-server.py` renders a patient, study or series as PNGs with a folder layout an AI agent can browse. Each series gets anatomically ordered slices, per-window CT renderings, an overview contact sheet and JSON metadata, and a `README.md` at the top explains the layout.

Run it with no targets to **browse the server** in a terminal UI:
- type to search name, PatientID, accession, description or UID, with `mod:CT` and `date:2024-01..2024-06` filters;
- page with `n`/`p` and switch between patients and studies with `t`;
- press Enter to drill into a patient or a study's series;
- tick patients, studies or series with Space, then press `x` to export;
- reload a **recent export** selection from the side panel.

Run from the repo root (install [uv](https://docs.astral.sh/uv/) with `curl -LsSf https://astral.sh/uv/install.sh | sh`; `uv run` installs the dependencies itself):

```bash
uv run scripts/dicom-export/export-png-from-dicom-server.py -o ai-export          # browse and pick
uv run scripts/dicom-export/export-png-from-dicom-server.py <id-or-uid> [more ...] -o ai-export
# or: pip install pydicom numpy pillow textual && python3 scripts/dicom-export/export-png-from-dicom-server.py ...
```

For scripts and AI agents, `--list studies|patients|series --search "smith mod:CT" --page 2 [--json]` prints one page and exits. Pass a patient to `--list studies` to see their studies, or a study to `--list series` to see its series. `--recent` lists recent export selections and `--recent 1 -o out` repeats the latest one. Recent selections are stored as Orthanc IDs only, in `~/.local/state/rp-connect/export-history.json`.

Targets can be Orthanc IDs, PatientIDs, Study/Series/SOP Instance UIDs or accession numbers.

Output is anonymised by default: names, IDs, UIDs and dates are removed, and dates become day offsets. Use `--no-anonymise` to keep them. Text burned into the pixels (common on ultrasound and secondary captures) is **not** removed. Run with `--help` for options such as `--window`, `--max-size` and `--jobs`.

Some instances are stored in Orthanc as a header with no pixel data, usually because an upload was incomplete. These can't be exported. The exporter prints a warning and shows them as "+N missing" in the generated README and as `instances_without_pixel_data` in `series.json`. To fix them, delete the broken instances from Orthanc and send the study again from its source.
