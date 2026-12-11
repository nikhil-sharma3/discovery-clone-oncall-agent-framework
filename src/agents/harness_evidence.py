"""Keep deployment facts together without resending templates or diagnostic logs."""

import json


def compact_harness_evidence(tool: str, output: object) -> str | None:  # noqa: C901
    if not tool.startswith("harness_"):
        return None
    try:
        data = output
        if isinstance(output, str):
            decoder = json.JSONDecoder()
            data, end = decoder.raw_decode(output.lstrip())
            remainder = output.lstrip()[end:].strip()
            # Also handle legacy cached results produced before response
            # de-duplication. Never ignore a different document or an error.
            while remainder:
                duplicate, end = decoder.raw_decode(remainder)
                if duplicate != data:
                    return None
                remainder = remainder[end:].strip()
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("inputSetYaml"), str):
        # The template contains <+input>; it must never replace resolved inputs.
        return json.dumps(
            {
                key: data[key]
                for key in ("executionId", "inputSetYaml", "openInHarness")
                if key in data
            },
            ensure_ascii=False,
        )
    execution = data.get("execution")
    if not isinstance(execution, dict) or not isinstance(execution.get("stages"), list):
        return None

    def stage_facts(node: dict) -> dict:
        # Keep all target IDs/statuses, including children of parallel stages.
        keys = (
            "name",
            "identifier",
            "status",
            "type",
            "started_at",
            "ended_at",
            "failure_message",
            "service",
            "environment",
            "infrastructure",
            "artifact",
            "artifacts",
            "rollback",
            "steps",
            "stages",
        )
        result = {key: node[key] for key in keys if key in node}
        for key in ("steps", "stages"):
            if isinstance(result.get(key), list):
                result[key] = [
                    stage_facts(child)
                    for child in result[key]
                    if isinstance(child, dict)
                ]
        return result

    facts = {
        key: execution[key]
        for key in ("pipeline", "execution", "timing", "openInHarness")
        if key in execution
    }
    facts["stages"] = [
        stage_facts(stage) for stage in execution["stages"] if isinstance(stage, dict)
    ]
    return json.dumps(facts, ensure_ascii=False)
