"""Cosmos DB data reset via per-document delete (Option A, data-plane RBAC).

Deletes every document from the selected containers in the ``telecom_audit`` database
while leaving the containers, their indexing policy, and the protected
``change_records`` container intact. Guardrails:

* the target account must match the allowlist for the requested environment;
* the protected containers are never selected, even if explicitly requested;
* dry-run is the default -- documents are deleted only with ``--execute``.

The per-document delete path is used (rather than recreating containers) so we
never need control-plane permissions and never disturb container configuration.
"""

import argparse
import sys
from dataclasses import dataclass, field

from admin.env_reset import allowlists

GuardrailError = allowlists.GuardrailError

DEFAULT_TARGET_CONTAINERS = ("invoices", "inventory", "service-orders")

DELETE_QUERY = "SELECT * FROM c"


@dataclass
class ContainerResetResult:
    container: str
    dry_run: bool
    planned_count: int = 0
    deleted_count: int = 0
    failures: list = field(default_factory=list)


def select_containers_to_reset(available, *, requested, protected) -> list:
    available_set = {c for c in available}
    protected_set = {p.casefold() for p in protected}

    selected = []
    for name in requested:
        if name.casefold() in protected_set:
            raise GuardrailError(
                f"Container '{name}' is protected and cannot be reset"
            )
        if name not in available_set:
            raise GuardrailError(
                f"Requested container '{name}' does not exist in the target database"
            )
        selected.append(name)
    return sorted(selected)


def get_partition_key_path(container) -> str:
    return get_partition_key_paths(container)[0]


def get_partition_key_paths(container) -> list:
    props = container.read()
    paths = props.get("partitionKey", {}).get("paths", [])
    if not paths:
        raise GuardrailError("Container has no partition key path")
    return list(paths)


def extract_partition_key_value(document, pk_path: str):
    segments = [s for s in pk_path.split("/") if s]
    value = document
    for segment in segments:
        if not isinstance(value, dict) or segment not in value:
            return None
        value = value[segment]
    return value


def build_partition_key(document, pk_paths):
    if isinstance(pk_paths, str):
        paths = [pk_paths]
    else:
        paths = list(pk_paths)
    values = [extract_partition_key_value(document, path) for path in paths]
    return values[0] if len(values) == 1 else values


def plan_deletions(documents, pk_paths) -> list:
    plan = []
    for document in documents:
        plan.append((document["id"], build_partition_key(document, pk_paths)))
    return plan


def _delete_item_with_fallback(container, item_id, pk_value) -> None:
    try:
        container.delete_item(item=item_id, partition_key=pk_value)
        return
    except Exception as exc:  # noqa: BLE001 - retry with alternate key shape
        if "fewer components" not in str(exc):
            raise
        if isinstance(pk_value, list):
            alt = pk_value[0] if len(pk_value) == 1 else pk_value
        else:
            alt = [pk_value]
        container.delete_item(item=item_id, partition_key=alt)


def execute_container_reset(container, name: str, *, dry_run: bool, progress=None) -> ContainerResetResult:
    pk_paths = get_partition_key_paths(container)
    documents = container.query_items(
        query=DELETE_QUERY,
        enable_cross_partition_query=True,
    )
    plan = plan_deletions(documents, pk_paths)
    result = ContainerResetResult(
        container=name, dry_run=dry_run, planned_count=len(plan)
    )
    if dry_run:
        return result
    total = len(plan)
    for index, (item_id, pk_value) in enumerate(plan, start=1):
        try:
            _delete_item_with_fallback(container, item_id, pk_value)
            result.deleted_count += 1
            if progress is not None:
                progress("ok", index, total, name, item_id, None)
        except Exception as exc:  # noqa: BLE001 - report and continue
            result.failures.append((item_id, str(exc)))
            if progress is not None:
                progress("fail", index, total, name, item_id, exc)
    return result


def _build_clients(account: str, *, env: str = "dev"):
    from admin.env_reset import cosmos_connection

    return cosmos_connection.get_database_client(
        account, allowlists.COSMOS_DATABASE, env=env
    )


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Reset Cosmos data for an environment")
    parser.add_argument("--env", required=True, choices=sorted(allowlists.ENVIRONMENTS))
    parser.add_argument(
        "--containers",
        default=",".join(DEFAULT_TARGET_CONTAINERS),
        help="Comma-separated container names to reset",
    )
    parser.add_argument("--execute", action="store_true", help="Perform deletions (default dry-run)")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    target = allowlists.resolve_env(args.env)
    allowlists.assert_allowed_cosmos_account(args.env, target.cosmos_account)

    dry_run = not args.execute
    requested = [c.strip() for c in args.containers.split(",") if c.strip()]

    database = _build_clients(target.cosmos_account, env=args.env)
    available = [c["id"] for c in database.list_containers()]
    selected = select_containers_to_reset(
        available,
        requested=requested,
        protected=allowlists.PROTECTED_COSMOS_CONTAINERS,
    )

    mode = "DRY-RUN" if dry_run else "EXECUTE"
    print(f"[{mode}] account={target.cosmos_account} database={allowlists.COSMOS_DATABASE}")

    def _progress(status, index, total, container_name, item_id, exc):
        if status == "fail":
            print(f"  [{container_name} {index}/{total}] FAIL {item_id}: {exc}", flush=True)
        elif index == total or index % 100 == 0:
            print(f"  [{container_name} {index}/{total}] deleted", flush=True)

    total_failures = 0
    for name in selected:
        container = database.get_container_client(name)
        result = execute_container_reset(
            container, name, dry_run=dry_run, progress=None if dry_run else _progress
        )
        if dry_run:
            print(f"  {name}: {result.planned_count} documents would be deleted")
        else:
            total_failures += len(result.failures)
            print(
                f"  {name}: deleted {result.deleted_count} "
                f"failed {len(result.failures)} of {result.planned_count}"
            )
    if dry_run:
        print("[DRY-RUN] no documents deleted. Pass --execute to delete.")
        return 0
    if total_failures:
        print(f"[EXECUTE] completed with {total_failures} failures")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
