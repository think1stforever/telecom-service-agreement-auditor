from pathlib import Path


WORKFLOW = (
    Path(__file__).resolve().parents[2]
    / ".github"
    / "workflows"
    / "deploy_snowflake_schema.yml"
)


def test_reusable_workflow_honors_explicit_environment_input_for_release_events():
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert 'if [ -n "${{ inputs.environment }}" ]; then' in workflow
    assert (
        'elif [ -n "${{ inputs.environment }}" ] && [ "${{ inputs.plan_only }}" = "true" ]; then'
        in workflow
    )
