"""Restore the golden dataset by uploading SOF and Inventory files into the
deployed ingestion blob-trigger paths, letting the live pipeline repopulate
Snowflake and Cosmos.

Scope is SOF + Inventory only. Invoices are 71 PDFs with no raw SA ingestion
trigger; they are restored by an operator who confirms the golden invoices are
in the shared mailbox and calls ``POST /email/v1/processinvoiceemails`` on the
deployed email microservice. This script prints that reminder and never uploads
invoices.

Dry-run is the default; uploads happen only with ``--execute``.
"""

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

from admin.env_reset import allowlists, golden_manifest


@dataclass
class UploadResult:
    dry_run: bool
    planned_count: int = 0
    uploaded_count: int = 0
    uploaded: list = field(default_factory=list)


def local_path_for(source_name: str, local_root) -> Path:
    segments = source_name.split("/")
    return Path(local_root, *segments)


def check_local_files(plan, local_root):
    present = []
    missing = []
    for item in plan:
        if local_path_for(item.source_name, local_root).is_file():
            present.append(item)
        else:
            missing.append(item.source_name)
    return present, missing


def upload_plan(plan, *, uploader, local_root, dry_run) -> UploadResult:
    result = UploadResult(dry_run=dry_run, planned_count=len(plan))
    for item in plan:
        if dry_run:
            continue
        data = local_path_for(item.source_name, local_root).read_bytes()
        uploader.upload(
            item.dest_container,
            item.dest_blob_name,
            data,
            item.content_type,
        )
        result.uploaded.append((item.dest_container, item.dest_blob_name))
        result.uploaded_count += 1
    return result


def invoice_reminder_text() -> str:
    return (
        "Invoices are operator-manual: confirm the golden invoices are in the "
        "shared mailbox, then call POST /email/v1/processinvoiceemails on the "
        "deployed email microservice to trigger DI extraction and ingestion."
    )


def _build_uploader(account: str):
    from admin.env_reset import blob_uploader

    return blob_uploader.BlobUploader(account)


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Restore golden SOF/Inventory files")
    parser.add_argument("--env", required=True, choices=sorted(allowlists.ENVIRONMENTS))
    parser.add_argument(
        "--manifest",
        required=True,
        help="Path to the golden dataset filelist.json",
    )
    parser.add_argument(
        "--local-root",
        required=True,
        help="Local directory containing the golden dataset files",
    )
    parser.add_argument(
        "--types",
        default=",".join(golden_manifest.RESTORABLE_TYPES),
        help="Comma-separated restore types (sof,inventory)",
    )
    parser.add_argument(
        "--vendor-slug",
        default="apex-fiber-fiber-llc",
        help="Vendor path segment used in ingestion blob paths",
    )
    parser.add_argument(
        "--inventory-container",
        required=True,
        help="Blob container backing INVENTORY_CONTAINER in the target env",
    )
    parser.add_argument(
        "--ingest-account",
        required=True,
        help="Storage account hosting the target env ingestion containers",
    )
    parser.add_argument("--execute", action="store_true", help="Upload files (default dry-run)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    target = allowlists.resolve_env(args.env)
    dry_run = not args.execute

    try:
        allowlists.assert_allowed_ingest_account(args.env, args.ingest_account)
    except allowlists.GuardrailError as exc:
        print(f"[ERROR] {exc}")
        return 1

    manifest = golden_manifest.load_manifest(args.manifest)
    types = tuple(t.strip() for t in args.types.split(",") if t.strip())
    plan = golden_manifest.build_restore_plan(
        manifest,
        vendor_slug=args.vendor_slug,
        inventory_container=args.inventory_container,
        types=types,
    )

    present, missing = check_local_files(plan, args.local_root)
    if missing:
        print(f"[ERROR] {len(missing)} golden files missing locally:")
        for name in missing:
            print(f"  MISSING {name}")
        print("Download the golden dataset before restoring.")
        return 1

    mode = "DRY-RUN" if dry_run else "EXECUTE"
    print(f"[{mode}] env={target.name} files_planned={len(plan)}")
    for item in plan:
        print(f"  {item.category}: {item.source_name} -> {item.dest_container}/{item.dest_blob_name}")

    if dry_run:
        print("[DRY-RUN] no files uploaded. Pass --execute to upload.")
        print(f"[REMINDER] {invoice_reminder_text()}")
        return 0

    uploader = _build_uploader(args.ingest_account)
    result = upload_plan(plan, uploader=uploader, local_root=args.local_root, dry_run=False)
    print(f"[EXECUTE] uploaded {result.uploaded_count} files")
    print(f"[REMINDER] {invoice_reminder_text()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
