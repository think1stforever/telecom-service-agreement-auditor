"""Golden dataset manifest parsing and restore-plan construction.

Reads the golden dataset ``filelist.json`` (the authoritative blob listing for
``sa-golden-dataset``), classifies each file by its top-level folder, and maps
the SOF and Inventory files to the ingestion blob-trigger destinations the
deployed pipeline listens on.

Invoices are intentionally excluded from the restore plan: they are PDFs with no
raw SA ingestion trigger and are restored by an operator-triggered upstream
pipeline (POST /email/v1/processinvoiceemails). ``load_manifest`` still returns
invoice entries so verification can count expected rows.
"""

import json
from dataclasses import dataclass
from pathlib import Path


class ManifestError(Exception):
    pass


CATEGORY_BY_FOLDER = {
    "SOF": "sof",
    "Inventory": "inventory",
    "Invoices": "invoice",
}

RESTORABLE_TYPES = ("sof", "inventory")

_DEST_KIND = {
    "sof": "incoming/pdf",
    "inventory": "incoming/csv",
}


@dataclass(frozen=True)
class GoldenFile:
    source_name: str
    category: str
    size: int
    content_type: str


@dataclass(frozen=True)
class RestorePlanItem:
    source_name: str
    category: str
    dest_container: str
    dest_blob_name: str
    size: int
    content_type: str


def load_manifest(path) -> list[GoldenFile]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    files = []
    for entry in data.get("files", []):
        name = entry["name"]
        top = name.split("/", 1)[0]
        category = CATEGORY_BY_FOLDER.get(top)
        if category is None:
            raise ManifestError(
                f"Unrecognized top-level folder '{top}' for golden file '{name}'"
            )
        files.append(
            GoldenFile(
                source_name=name,
                category=category,
                size=int(entry.get("size", 0)),
                content_type=entry.get("contentType", ""),
            )
        )
    return files


def count_by_category(manifest) -> dict:
    counts: dict = {}
    for golden_file in manifest:
        counts[golden_file.category] = counts.get(golden_file.category, 0) + 1
    return counts


def _basename(source_name: str) -> str:
    return source_name.rsplit("/", 1)[-1]


def build_restore_plan(
    manifest,
    *,
    vendor_slug: str,
    inventory_container: str,
    types=RESTORABLE_TYPES,
) -> list[RestorePlanItem]:
    for requested in types:
        if requested not in RESTORABLE_TYPES:
            allowed = ", ".join(RESTORABLE_TYPES)
            raise ManifestError(
                f"Unsupported restore type '{requested}'. Allowed: {allowed}"
            )

    container_by_category = {
        "sof": "sa-orderforms",
        "inventory": inventory_container,
    }

    plan: list[RestorePlanItem] = []
    for category in RESTORABLE_TYPES:
        if category not in types:
            continue
        matching = sorted(
            (f for f in manifest if f.category == category),
            key=lambda f: f.source_name,
        )
        kind = _DEST_KIND[category]
        container = container_by_category[category]
        for golden_file in matching:
            dest_blob_name = f"{kind}/{vendor_slug}/{_basename(golden_file.source_name)}"
            plan.append(
                RestorePlanItem(
                    source_name=golden_file.source_name,
                    category=category,
                    dest_container=container,
                    dest_blob_name=dest_blob_name,
                    size=golden_file.size,
                    content_type=golden_file.content_type,
                )
            )
    return plan
