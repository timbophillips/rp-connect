#!/usr/bin/env python3
"""List (or delete with --delete) image instances that Orthanc stored without pixel data.

These header-only files come from incomplete uploads. With OverwriteInstances and the
reject-images-without-pixels.lua filter (see docker-compose.yml), re-sending a study replaces
them, so use this to check what is still broken. Without those settings, Orthanc discards the
complete copy as a duplicate: delete these first, then send the studies again.
Uses only the Python standard library.
"""
import argparse
import collections
import json
import os
import urllib.request

PAGE = 5000


def call(url, path, body=None, method=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url + path, data=data, method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(request, timeout=300) as response:
        text = response.read()
    return json.loads(text) if text else None


def candidates(url):
    since = 0
    while True:
        page = call(url, "/tools/find", {"Level": "Instance", "Query": {}, "Since": since, "Limit": PAGE,
                                         "ResponseContent": ["Metadata", "Parent"]})
        for instance in page:
            if "PixelDataOffset" not in instance["Metadata"]:
                yield instance
        if len(page) < PAGE:
            return
        since += PAGE


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default=os.environ.get("ORTHANC_URL", "http://localhost:8042"))
    parser.add_argument("--delete", action="store_true", help="delete them (default: only list)")
    args = parser.parse_args()
    url = args.url.rstrip("/")

    groups = collections.defaultdict(list)
    for instance in candidates(url):
        groups[instance["ParentSeries"], instance["Metadata"].get("SopClassUid")].append(instance["ID"])

    broken = collections.defaultdict(list)
    for (series_id, _), ids in groups.items():
        # Images have Rows; SR, PR, raw data, PDFs and similar objects legitimately have no pixels.
        if "Rows" in call(url, f"/instances/{ids[0]}/simplified-tags"):
            broken[series_id] += ids

    for series_id, ids in broken.items():
        series = call(url, f"/series/{series_id}")
        tags = series["MainDicomTags"]
        study = call(url, f"/studies/{series['ParentStudy']}")["MainDicomTags"]
        print(f"{len(ids):5} of {len(series['Instances']):5}  {study.get('AccessionNumber', '')}  "
              f"{study.get('StudyDescription', '')} / {tags.get('SeriesNumber', '')} {tags.get('SeriesDescription', '')}")
        if args.delete:
            call(url, "/tools/bulk-delete", {"Resources": ids})
    total = sum(map(len, broken.values()))
    verb = "Deleted" if args.delete else "Found"
    print(f"{verb} {total} images without pixel data in {len(broken)} series."
          + ("" if args.delete or not total else " Re-run with --delete to remove them."))


if __name__ == "__main__":
    main()
