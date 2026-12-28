"""Only authenticated task input defines the scope. Tool outcomes supply evidence."""

import hashlib
import re
from uuid import uuid4

from agent_harness.domain.models import (
    FileRef,
    ListArgs,
    MemoryArgs,
    Observation,
    SearchArgs,
    TaskSpec,
    TaskState,
    TaskStep,
    WriteArgs,
)
from agent_harness.domain.transitions import Conflict
from agent_harness.security.memory import normalize

FILE = re.compile(r"[\w-]+(?:/[\w-]+)*\.[a-zA-Z0-9]{1,12}(?![a-zA-Z0-9])")
READ_ONLY = re.compile(
    r"(?i)read[- ]only|no writes?|do not (?:write|modify)|只读|禁止写|不得修改"
)


def create(s, now, spec: TaskSpec):
    steps = [TaskStep(**step.model_dump()) for step in spec.steps] or [
        TaskStep(goal=s.prompt)
    ]
    return TaskState(
        session_id=s.id,
        run_id=s.run_id,
        updated_at=now,
        goal=s.prompt,
        steps=steps,
        current_step_id=steps[0].id,
        **spec.model_dump(exclude={"steps"}),
    )


def revise(s, revision, now, **changes):
    task = s.task_state
    if task.revision != revision:
        raise Conflict
    s.task_state = TaskState.model_validate(
        {**task.model_dump(), **changes, "revision": revision + 1, "updated_at": now}
    )


def clarify(s, revision, now, prompt, spec):
    if s.status != "waiting_user" or s.task_state.revision != revision:
        raise Conflict
    if prompt is not None:
        s.prompt = prompt
    changes = {"drift_count": 0, "goal": s.prompt}
    if spec is not None or (prompt is not None and not s.task_state.steps[0].tool):
        # Keep the evidence ledger and run-wide replan limit across user revisions.
        replacement = create(s, now, spec or TaskSpec())
        changes.update(
            steps=replacement.steps, current_step_id=replacement.current_step_id
        )
        if spec is not None:
            changes.update(spec.model_dump(exclude={"steps"}))
    revise(s, revision, now, **changes)
    s.status, s.reason, s.call, s.approval = "running", None, None, None
    s.budget.checkpoint = now


def discovery_paths(task):
    if task.allowed_paths is not None:
        return task.allowed_paths
    text = " ".join([task.goal, *task.constraints, *task.success_criteria])
    return (
        FILE.findall(re.sub(r"(?:请)?(?:读取|查看|总结|写入|保存到)", " ", text))
        or None
    )


def in_scope(task, call):
    step = task.current
    if not step or (step.tool and step.tool != call.name):
        return False
    text = " ".join([task.goal, *task.constraints, *task.success_criteria])
    if call.risk == "danger_write" and (task.read_only or READ_ONLY.search(text)):
        return False
    if isinstance(call.args, MemoryArgs):
        return task.remember and (
            not task.memory_topics
            or normalize(call.args.topic) in {normalize(t) for t in task.memory_topics}
        )
    if isinstance(call.args, (ListArgs, SearchArgs)):
        return not step.path and task.allowed_paths != []
    path = call.args.path
    if task.allowed_paths is not None and path not in task.allowed_paths:
        return False
    if (
        call.risk == "danger_write"
        and re.match(r"(?i)^\s*(?:read\b|summarize\b|读取|查看|总结)", task.goal)
        and not re.search(r"(?i)write|save|写|保存", task.goal)
    ):
        return False
    if step.path:
        if path != step.path:
            return False
    elif task.allowed_paths is None:
        # M1 free text may name a concrete file without a structured plan.
        names = discovery_paths(task)
        if names and path not in names:
            return False
    if isinstance(call.args, WriteArgs) and step.expected_sha256:
        return checksum(call.args.content) == step.expected_sha256
    return True


def checksum(text):
    return hashlib.sha256(text.encode()).hexdigest()


def observe(s, result, now):
    """Commit the request/result pair and progress in the same JSONL event."""
    task, call = s.task_state, s.call
    event_id = uuid4()
    call.status, call.result_ref = "succeeded", str(call.id)
    memory = isinstance(call.args, MemoryArgs)
    written = isinstance(call.args, WriteArgs)
    content = call.args.content if written else result
    version = checksum(content)
    if s.budget.evidence and s.budget.evidence != version:
        s.budget.repeats = 1
    s.budget.evidence = version
    path = getattr(call.args, "path", "")
    s.history.append(
        Observation(
            name=call.name,
            call_id=call.id,
            path=path,
            result=result,
            seq=s.seq + 1,
            event_id=event_id,
            request=None if memory else call.args,
        )
    )
    files = task.key_files
    step = task.current
    progress = memory and result != "unchanged"
    if not memory and not path:
        progress = not any(
            obs.request == call.args and obs.result == result for obs in s.history[:-1]
        )
    if path:
        progress = not any(f.path == path and f.version == version for f in files)
        files = [f for f in files if f.path != path][-4:] + [
            FileRef(
                path=path,
                version=version,
                source_event_id=event_id,
                snippet=content[:160],
            )
        ]
    if step.tool and not memory:
        # A separate requested operation can verify the same version again.
        progress = True
    if step.expected_sha256:
        progress = version == step.expected_sha256
    changes = {
        "key_files": files,
        "drift_count": 0 if progress else task.drift_count + 1,
    }
    if progress:
        steps = list(task.steps)
        index = steps.index(step)
        steps[index] = step.model_copy(
            update={
                "evidence_refs": [*step.evidence_refs, event_id],
                "status": "completed" if step.tool else "pending",
            }
        )
        changes.update(steps=steps, evidence_refs=[*task.evidence_refs, event_id])
        if step.tool:
            changes["current_step_id"] = (
                steps[index + 1].id if index + 1 < len(steps) else None
            )
    revise(s, task.revision, now, **changes)
    return event_id


def complete(s, now):
    """Close an open-ended file task only with evidence from verified tool calls."""
    task = s.task_state
    step = task.current
    if step and not step.tool and step.evidence_refs:
        revise(
            s,
            task.revision,
            now,
            steps=[step.model_copy(update={"status": "completed"})],
            current_step_id=None,
        )


def drift(s, now):
    task = s.task_state
    if not task.drift_count:
        return None
    if task.replan_count:
        return "drift"
    if task.drift_count >= 2:
        revise(
            s,
            task.revision,
            now,
            replan_count=1,
            replan_step=s.budget.steps + 1,
            drift_count=0,
        )
        return "replan"
    return None


def input_text(prompt, task):
    extra = [
        *task.constraints,
        *task.success_criteria,
        *(task.allowed_paths or []),
        *task.memory_topics,
    ]
    for step in task.steps:
        if step.tool:
            extra.extend([step.goal, step.path or step.tool])
    return "\n".join([prompt, *extra])
