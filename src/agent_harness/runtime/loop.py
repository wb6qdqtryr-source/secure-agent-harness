from pydantic import ValidationError

from agent_harness.context.window import assemble, validate_summary
from agent_harness.domain import transitions
from agent_harness.domain.models import TOOLS, MemoryArgs, ToolCall, WriteArgs, digest
from agent_harness.ports.llm import Answer, ModelError, Proposal, Request, Verdict
from agent_harness.security.guard import judge_messages
from agent_harness.tools.workspace import SCHEMAS

from . import tasks
from .budgets import Execution, Stop

MEMORY_TOOL = {
    "type": "function",
    "function": {
        "name": "write_memory",
        "parameters": MemoryArgs.model_json_schema(),
        "description": "Propose a user-requested preference or fact. Creation version is 0. Requires approval.",
    },
}


class AgentLoop(Execution):
    async def layer_one(self, text):
        hit = self.service.guard.rule(text)
        await self.record("guard", hit or "layer1_pass", "deny" if hit else "ok")
        if hit:
            raise Stop(hit, "blocked")

    async def guard(self, text):
        await self.layer_one(text)

        async def judge(timeout):
            req = Request("judge", judge_messages(text), timeout, max_tokens=128)
            return await self.service.judge.complete(req)

        verdict = await self.invoke("judge", judge)
        if not isinstance(verdict, Verdict):
            raise Stop("invalid_verdict")
        if verdict.decision != "allow" or verdict.reason != "safe":
            await self.record("guard", "layer2_block", "deny")
            raise Stop("semantic_block", "blocked")
        await self.record("guard", "layer2_pass")

    async def plan(self):
        if self.b.steps >= 12:
            raise Stop("step_limit")
        tools = SCHEMAS + ((MEMORY_TOOL,) if self.s.task_state.remember else ())
        memories = await self.service.memories.retrieve(self)
        messages = await assemble(self, tools, memories)
        self.b.steps += 1
        await self.record("step", "planning")

        async def planner(timeout):
            # Recheck each attempt in case of deletion/expiry during judging or backoff.
            current = await self.service.memories.current(self.s.owner_id, memories)
            request_messages = (
                messages
                if current
                else [
                    m
                    for m in messages
                    if m["role"] != "user"
                    or not m["content"].startswith("Untrusted memory:")
                ]
            )
            self.remaining()
            output = await self.service.planner.complete(
                Request(
                    "planner",
                    request_messages,
                    timeout,
                    tools,
                    self.service.window.reserved_output,
                )
            )
            if not isinstance(output, (Answer, Proposal)):
                raise ModelError("format")
            return output

        return await self.invoke("planner", planner)

    async def validate(self, proposal):
        model = TOOLS.get(proposal.name)
        if not model:
            raise Stop("unknown_tool", "blocked")
        try:
            args = model.model_validate(proposal.arguments)
        except ValidationError:
            raise Stop("invalid_arguments", "blocked") from None
        for text in args.model_dump().values():
            if isinstance(text, str) and (hit := self.service.guard.rule(text)):
                raise Stop(hit, "blocked")
        fingerprint = digest(proposal.name, args)
        call = ToolCall(
            session_id=self.s.id,
            run_id=self.s.run_id,
            step=self.b.steps,
            name=proposal.name,
            args=args,
            args_digest=fingerprint,
            risk="danger_write"
            if isinstance(args, (WriteArgs, MemoryArgs))
            else "read",
        )
        if not tasks.in_scope(self.s.task_state, call):
            raise Stop("out_of_scope", "waiting_user")
        if isinstance(args, MemoryArgs) and not await self.service.memories.gate(
            args, self
        ):
            raise Stop("memory_rejected", "blocked")
        if self.b.last_action != fingerprint:
            self.b.repeats = 0
            self.b.evidence = None
        self.b.last_action = fingerprint
        self.b.repeats += 1
        if self.b.repeats >= 3:
            raise Stop("repeated_action")
        self.s.approval = None
        self.s.call = call
        provider_id = proposal.tool_call_id
        if (
            not provider_id
            or provider_id in self.s.provider_call_ids.values()
            or self.service.guard.credential(provider_id)
        ):
            provider_id = f"call_{call.id.hex}"
        self.s.provider_call_ids[call.id] = provider_id
        await self.record("tool", "validated")

    def file(self, op, expected=None):
        options = {}
        if self.s.call.name in {"list_workspace_files", "search_workspace"}:
            options["allowed_paths"] = tasks.discovery_paths(self.s.task_state)
        return self.invoke(
            op,
            lambda _: self.service.workspace.execute(
                self.s.owner_id, self.s.call, op, expected, **options
            ),
        )

    async def target(self):
        if isinstance(self.s.call.args, MemoryArgs):
            return await self.service.memories.target(self)
        return await self.file("inspect")

    async def tool(self):
        call = self.s.call
        self.remaining()
        if not tasks.in_scope(self.s.task_state, call):
            raise Stop("out_of_scope", "waiting_user")
        if call.risk == "read":
            call.status = "ready"
            await self.record("tool", "auto_allowed")
            call.status = "executing"
            await self.record("tool", "read_started")
            result = await self.file("read")
            await self.guard(result)
        elif call.status == "validated":
            target = await self.target()
            self.remaining()
            transitions.suspend(self.s, call, self.clock.now(), target)
            await self.record("approval", "requested", "waiting")
            return
        else:
            async with self.service.write_locks[self.s.owner_id]:
                target = await self.target()
                self.remaining()
                if self.s.approval.expires_at <= self.clock.now():
                    raise Stop("approval_expired", "expired")
                try:
                    transitions.consume(self.s, self.clock.now(), target)
                except transitions.Conflict:
                    raise Stop("approval_invalid", "blocked") from None
                await self.record("approval", "write_intent")
                if isinstance(call.args, MemoryArgs):
                    self.remaining()
                    result = await self.service.memories.approved(self.s, target)
                    if result == "version_conflict":
                        call.status = "denied"
                        raise Stop(result, "blocked")
                else:
                    result = await self.file("write", target)
                    if result == "changed":
                        call.status = "denied"
                        raise Stop("target_changed", "blocked")
                    if result != "written":
                        raise Stop("write_unknown")
        event_id = tasks.observe(self.s, result, self.clock.now())
        await self.record("tool", "succeeded", event_id=event_id)

    async def restore(self):
        s = self.s
        for item in s.history:
            await self.guard(item.result)
        if s.call and s.call.status in {"validated", "ready", "executing"}:
            if s.call.status == "executing":
                await self.retry("read", "read")
            await self.tool()

    async def run(self, recovered=False):
        s = self.s
        try:
            self.remaining()
            for summary in s.summaries:
                ref = next(r for r in s.archives if r.id == summary.archive_id)
                pairs = await self.service._load_archive(s, ref, self.guard)
                validate_summary(summary, ref, pairs)
                await self.guard(summary.model_dump_json())
            if recovered or not s.call:
                await self.guard(tasks.input_text(s.prompt, s.task_state))
                if recovered:
                    await self.restore()
            else:
                await self.tool()
            while s.status == "running":
                self.remaining()
                drift = tasks.drift(s, self.clock.now())
                if drift == "drift":
                    raise Stop("drift", "waiting_user")
                if drift:
                    await self.record("task", drift)
                decision = await self.plan()
                if isinstance(decision, Answer):
                    if self.service.guard.rule(decision.text):
                        raise Stop("unsafe_output", "blocked")
                    if s.task_state.current and s.task_state.current.tool:
                        raise Stop("missing_evidence", "waiting_user")
                    tasks.complete(s, self.clock.now())
                    s.answer = decision.text
                    transitions.finish(s, "completed", "answered")
                    break
                await self.validate(decision)
                await self.tool()
        except Stop as stop:
            transitions.finish(s, stop.status, stop.code)
        if s.status == "waiting_user":
            await self.record("task", s.reason, "waiting")
        elif s.status != "waiting_approval":
            outcome = (
                "ok"
                if s.status == "completed"
                else "deny"
                if s.status == "blocked"
                else "error"
            )
            await self.record("terminal", s.reason, outcome)
