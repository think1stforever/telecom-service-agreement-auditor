from pathlib import Path

from admin.env_reset import golden_manifest, restore_golden


class FakeUploader:
    def __init__(self):
        self.uploads = []

    def upload(self, container, blob_name, data, content_type):
        self.uploads.append((container, blob_name, bytes(data), content_type))


def _item(source_name, category, container, blob_name, content_type):
    return golden_manifest.RestorePlanItem(
        source_name=source_name,
        category=category,
        dest_container=container,
        dest_blob_name=blob_name,
        size=len(source_name),
        content_type=content_type,
    )


def test_check_local_files_reports_missing(tmp_path):
    (tmp_path / "SOF").mkdir()
    (tmp_path / "SOF" / "a.pdf").write_bytes(b"x")
    plan = [
        _item("SOF/a.pdf", "sof", "sa-orderforms", "incoming/pdf/v/a.pdf", "application/pdf"),
        _item("SOF/b.pdf", "sof", "sa-orderforms", "incoming/pdf/v/b.pdf", "application/pdf"),
    ]

    present, missing = restore_golden.check_local_files(plan, tmp_path)

    assert [i.source_name for i in present] == ["SOF/a.pdf"]
    assert missing == ["SOF/b.pdf"]


def test_upload_plan_dry_run_uploads_nothing(tmp_path):
    (tmp_path / "SOF").mkdir()
    (tmp_path / "SOF" / "a.pdf").write_bytes(b"hello")
    plan = [
        _item("SOF/a.pdf", "sof", "sa-orderforms", "incoming/pdf/v/a.pdf", "application/pdf"),
    ]
    uploader = FakeUploader()

    result = restore_golden.upload_plan(
        plan, uploader=uploader, local_root=tmp_path, dry_run=True
    )

    assert uploader.uploads == []
    assert result.uploaded_count == 0
    assert result.planned_count == 1


def test_upload_plan_execute_uploads_bytes_and_dest(tmp_path):
    (tmp_path / "SOF").mkdir()
    (tmp_path / "SOF" / "a.pdf").write_bytes(b"hello")
    plan = [
        _item("SOF/a.pdf", "sof", "sa-orderforms", "incoming/pdf/v/a.pdf", "application/pdf"),
    ]
    uploader = FakeUploader()

    result = restore_golden.upload_plan(
        plan, uploader=uploader, local_root=tmp_path, dry_run=False
    )

    assert uploader.uploads == [
        ("sa-orderforms", "incoming/pdf/v/a.pdf", b"hello", "application/pdf")
    ]
    assert result.uploaded_count == 1


def test_local_path_for_joins_source_segments(tmp_path):
    path = restore_golden.local_path_for("SOF/From ApexFiber/a.pdf", tmp_path)
    assert path == Path(tmp_path, "SOF", "From ApexFiber", "a.pdf")


def test_invoice_reminder_mentions_manual_endpoint():
    text = restore_golden.invoice_reminder_text()
    assert "processinvoiceemails" in text


def test_main_rejects_non_allowlisted_ingest_account(capsys):
    exit_code = restore_golden.main(
        [
            "--env",
            "dev",
            "--manifest",
            "unused.json",
            "--local-root",
            ".",
            "--inventory-container",
            "sa-inventory",
            "--ingest-account",
            "sttelecomauditprod01",
        ]
    )
    assert exit_code == 1
    assert "not the allowlisted target" in capsys.readouterr().out
