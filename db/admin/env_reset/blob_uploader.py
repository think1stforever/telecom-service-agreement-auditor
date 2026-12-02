"""Blob uploader for the env-reset restore tooling (db-side).

Uploads golden files into the target environment's ingestion containers using
``DefaultAzureCredential``. Thin by design; the restore planning/upload logic
that needs unit coverage accepts an injected uploader.
"""

DEFAULT_ACCOUNT_URL_TEMPLATE = "https://{account}.blob.core.windows.net"


class BlobUploader:
    def __init__(self, account: str):
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import BlobServiceClient

        account_url = DEFAULT_ACCOUNT_URL_TEMPLATE.format(account=account)
        self._service = BlobServiceClient(
            account_url=account_url, credential=DefaultAzureCredential()
        )

    def upload(self, container: str, blob_name: str, data, content_type: str) -> None:
        from azure.storage.blob import ContentSettings

        blob_client = self._service.get_blob_client(container=container, blob=blob_name)
        blob_client.upload_blob(
            data,
            overwrite=True,
            content_settings=ContentSettings(content_type=content_type or None),
        )
