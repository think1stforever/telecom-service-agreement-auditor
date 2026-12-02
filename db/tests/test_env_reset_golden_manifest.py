import json

import pytest

from admin.env_reset import golden_manifest


def _write_manifest(tmp_path, files):
    payload = {
        "container": "sa-golden-dataset",
        "account": "sttelecomauditdev01",
        "fileCount": len(files),
        "files": files,
    }
    path = tmp_path / "filelist.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _entry(name, content_type, size=100):
    return {"name": name, "size": size, "contentType": content_type}


def test_load_manifest_classifies_by_top_folder(tmp_path):
    path = _write_manifest(
        tmp_path,
        [
            _entry("SOF/From ApexFiber/deal.pdf", "application/pdf"),
            _entry("Inventory/2025/list.csv", "text/csv"),
            _entry("Invoices/2025/inv.pdf", "application/pdf"),
        ],
    )

    files = golden_manifest.load_manifest(path)

    by_category = {f.category for f in files}
    assert by_category == {"sof", "inventory", "invoice"}


def test_load_manifest_rejects_unknown_top_folder(tmp_path):
    path = _write_manifest(tmp_path, [_entry("Other/x.pdf", "application/pdf")])

    with pytest.raises(golden_manifest.ManifestError):
        golden_manifest.load_manifest(path)


def test_build_restore_plan_defaults_to_sof_and_inventory_only(tmp_path):
    path = _write_manifest(
        tmp_path,
        [
            _entry("SOF/From ApexFiber/deal.pdf", "application/pdf"),
            _entry("Inventory/2025/list.csv", "text/csv"),
            _entry("Invoices/2025/inv.pdf", "application/pdf"),
        ],
    )
    manifest = golden_manifest.load_manifest(path)

    plan = golden_manifest.build_restore_plan(
        manifest,
        vendor_slug="apex-fiber-fiber-llc",
        inventory_container="sa-inventory",
    )

    categories = [item.category for item in plan]
    assert "invoice" not in categories


def test_build_restore_plan_enforces_sof_before_inventory(tmp_path):
    path = _write_manifest(
        tmp_path,
        [
            _entry("Inventory/2025/list.csv", "text/csv"),
            _entry("SOF/From ApexFiber/deal.pdf", "application/pdf"),
        ],
    )
    manifest = golden_manifest.load_manifest(path)

    plan = golden_manifest.build_restore_plan(
        manifest,
        vendor_slug="apex-fiber-fiber-llc",
        inventory_container="sa-inventory",
    )

    assert [item.category for item in plan] == ["sof", "inventory"]


def test_build_restore_plan_maps_sof_destination(tmp_path):
    path = _write_manifest(
        tmp_path,
        [_entry("SOF/From ApexFiber/deal file.pdf", "application/pdf")],
    )
    manifest = golden_manifest.load_manifest(path)

    plan = golden_manifest.build_restore_plan(
        manifest,
        vendor_slug="apex-fiber-fiber-llc",
        inventory_container="sa-inventory",
        types=("sof",),
    )

    item = plan[0]
    assert item.dest_container == "sa-orderforms"
    assert item.dest_blob_name == "incoming/pdf/apex-fiber-fiber-llc/deal file.pdf"


def test_build_restore_plan_maps_inventory_destination(tmp_path):
    path = _write_manifest(
        tmp_path,
        [_entry("Inventory/2025/list.csv", "text/csv")],
    )
    manifest = golden_manifest.load_manifest(path)

    plan = golden_manifest.build_restore_plan(
        manifest,
        vendor_slug="apex-fiber-fiber-llc",
        inventory_container="sa-inventory",
        types=("inventory",),
    )

    item = plan[0]
    assert item.dest_container == "sa-inventory"
    assert item.dest_blob_name == "incoming/csv/apex-fiber-fiber-llc/list.csv"


def test_build_restore_plan_is_deterministic_within_type(tmp_path):
    path = _write_manifest(
        tmp_path,
        [
            _entry("SOF/From ApexFiber/b.pdf", "application/pdf"),
            _entry("SOF/From ApexFiber/a.pdf", "application/pdf"),
        ],
    )
    manifest = golden_manifest.load_manifest(path)

    plan = golden_manifest.build_restore_plan(
        manifest,
        vendor_slug="apex-fiber-fiber-llc",
        inventory_container="sa-inventory",
        types=("sof",),
    )

    assert [item.source_name for item in plan] == [
        "SOF/From ApexFiber/a.pdf",
        "SOF/From ApexFiber/b.pdf",
    ]


def test_build_restore_plan_rejects_unknown_type(tmp_path):
    path = _write_manifest(tmp_path, [_entry("SOF/x.pdf", "application/pdf")])
    manifest = golden_manifest.load_manifest(path)

    with pytest.raises(golden_manifest.ManifestError):
        golden_manifest.build_restore_plan(
            manifest,
            vendor_slug="apex-fiber-fiber-llc",
            inventory_container="sa-inventory",
            types=("bogus",),
        )


def test_count_by_category(tmp_path):
    path = _write_manifest(
        tmp_path,
        [
            _entry("SOF/a.pdf", "application/pdf"),
            _entry("SOF/b.pdf", "application/pdf"),
            _entry("Inventory/c.csv", "text/csv"),
            _entry("Invoices/d.pdf", "application/pdf"),
        ],
    )
    manifest = golden_manifest.load_manifest(path)

    counts = golden_manifest.count_by_category(manifest)

    assert counts == {"sof": 2, "inventory": 1, "invoice": 1}
