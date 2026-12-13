#!/bin/bash

# ==============================================================================
# Orthanc Bulk Decompress Script
#
# Recursively decompresses files from an Orthanc StorageDirectory (created with
# StorageCompression: true) into a flat output folder of .dcm files using
# OrthancRecoverCompressedFile, while automatically skipping SQLite index files
# and Orthanc's internal JSON metadata attachments.
#
# Usage:
#   ./recover_orthanc_files.sh <source_storage_dir> <output_dir>
# ==============================================================================

set -u
set -o pipefail

# ==============================================================================
# Argument Validation & Pre-flight Checks
# ==============================================================================

if [ "$#" -ne 2 ]; then
    echo "Usage: $0 <source_storage_dir> <output_dir>" >&2
    exit 1
fi

SOURCE_DIR="$1"
OUTPUT_DIR="$2"

if ! command -v OrthancRecoverCompressedFile >/dev/null 2>&1; then
    echo "Error: 'OrthancRecoverCompressedFile' not found in PATH." >&2
    echo "Tip: Install the 'orthanc' package or run this inside your Orthanc Docker container." >&2
    exit 1
fi

if [ ! -d "$SOURCE_DIR" ]; then
    echo "Error: Source directory does not exist: $SOURCE_DIR" >&2
    exit 1
fi

mkdir -p "$OUTPUT_DIR"

# ==============================================================================
# Helper Functions
# ==============================================================================

# Checks if a file has the standard DICOM 'DICM' magic bytes (4449434d) at offset 128
has_dicm_magic() {
    local FILE="$1"
    local MAGIC_HEX
    MAGIC_HEX=$(dd if="$FILE" bs=1 skip=128 count=4 2>/dev/null | od -An -tx1 | tr -d '[:space:]')
    [ "$MAGIC_HEX" = "4449434d" ]
}

# Checks if a file appears to be JSON (first non-whitespace byte is '{' [7b] or '[' [5b])
is_json_file() {
    local FILE="$1"
    local FIRST_HEX
    FIRST_HEX=$(head -c 64 "$FILE" | tr -d '[:space:]' | od -An -tx1 -N 1 | tr -d '[:space:]')
    [ "$FIRST_HEX" = "7b" ] || [ "$FIRST_HEX" = "5b" ]
}

# ==============================================================================
# Main Processing Loop
# ==============================================================================

RECOVERED=0
SKIPPED=0
FAILED=0
PROCESSED=0

echo "Scanning $SOURCE_DIR..."
echo "Outputting recovered DICOMs to $OUTPUT_DIR..."

while IFS= read -r -d '' FILE; do
    PROCESSED=$((PROCESSED + 1))
    BASENAME="$(basename "$FILE")"

    # 1. Skip Orthanc SQLite index files and hidden/temp files
    case "$BASENAME" in
        index|index-wal|index-shm|index-journal|.*)
            SKIPPED=$((SKIPPED + 1))
            continue
            ;;
    esac

    # Skip empty files
    if [ ! -s "$FILE" ]; then
        SKIPPED=$((SKIPPED + 1))
        continue
    fi

    OUT_FILE="$OUTPUT_DIR/${BASENAME}.dcm"

    # Avoid overwriting if a duplicate filename somehow exists
    if [ -e "$OUT_FILE" ]; then
        OUT_FILE="$OUTPUT_DIR/${BASENAME}_${PROCESSED}.dcm"
    fi

    # 2. If the file is already an uncompressed DICOM, just copy it over
    if has_dicm_magic "$FILE"; then
        if cp "$FILE" "$OUT_FILE"; then
            RECOVERED=$((RECOVERED + 1))
        else
            FAILED=$((FAILED + 1))
            echo "[FAILED] Could not copy uncompressed DICOM: $FILE" >&2
        fi
        continue
    fi

    # 3. Decompress using OrthancRecoverCompressedFile
    if OrthancRecoverCompressedFile "$FILE" "$OUT_FILE" >/dev/null 2>&1; then
        # Orthanc also compresses its internal JSON attachments (DicomAsJson).
        # Remove them so the output folder only contains uploadable DICOMs.
        if [ ! -s "$OUT_FILE" ] || is_json_file "$OUT_FILE"; then
            rm -f "$OUT_FILE"
            SKIPPED=$((SKIPPED + 1))
        else
            RECOVERED=$((RECOVERED + 1))
        fi
    else
        # Clean up any partial output file left behind on failure
        rm -f "$OUT_FILE"
        # Non-compressed JSON/metadata files will fail decompression—treat as skipped
        if is_json_file "$FILE"; then
            SKIPPED=$((SKIPPED + 1))
        else
            FAILED=$((FAILED + 1))
            echo "[FAILED] Could not decompress: $FILE" >&2
        fi
    fi

    # Print periodic progress
    if [ $((PROCESSED % 200)) -eq 0 ]; then
        echo "Processed: $PROCESSED | Recovered DICOMs: $RECOVERED | Skipped (JSON/index): $SKIPPED | Failed: $FAILED"
    fi
done < <(find "$SOURCE_DIR" -type f -print0)

echo ""
echo "Done!"
echo "Total Processed: $PROCESSED | Recovered DICOMs: $RECOVERED | Skipped: $SKIPPED | Failed: $FAILED"
