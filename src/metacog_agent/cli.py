"""Command line interface: run, inspect-memory, replay, benchmark."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .benchmark import render_benchmark, run_benchmark
from .backends import AnthropicBackend, BackendRefusal, CompatibleBackend, OpenAIBackend
from .llm_planner import LLMPlanner, LLMPolicy
from .guardrail import Guardrail, GuardrailPolicy, ApprovalRequest, approve_all, deny_all
from .kernel import KernelConfig, KernelResult, MetacogKernel
from .ledger import AcceptanceClass, EvidenceLedger, LedgerError
from .memory import MemoryStore
from .tools import Sandbox, default_registry
from .hardware import npu_readiness

__all__ = ["build_parser", "main"]

DEFAULT_MEMORY = ".metacog/memory.sqlite"


def _interactive_approver(request: ApprovalRequest) -> bool:
    print("", file=sys.stderr)
    print(request.describe(), file=sys.stderr)
    answer = input("Approve this action? [y/N] ").strip().lower()
    return answer in {"y", "yes"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="metacog-agent",
        description="A metacognitive, self-evolving agent kernel: plan a DAG, gate every action, verify, learn.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # run ---------------------------------------------------------------
    run = sub.add_parser("run", help="run one goal through the five-stage loop")
    run.add_argument("goal", help="the goal in natural language")
    run.add_argument("--workspace", default=".", help="sandbox root (default: current directory)")
    run.add_argument("--memory", default=DEFAULT_MEMORY, help="SQLite memory path")
    run.add_argument("--context", action="append", default=[], metavar="KEY=VALUE", help="extra context")
    run.add_argument("--yes", action="store_true", help="auto-approve actions that need approval")
    run.add_argument("--dry-run", action="store_true", help="report writes without performing them")
    run.add_argument("--read-only", action="store_true", help="make the sandbox read-only")
    run.add_argument("--rollback-on-failure", action="store_true", help="undo restorable writes if a run fails")
    run.add_argument("--max-attempts", type=int, default=2)
    run.add_argument("--max-steps", type=int, default=12)
    run.add_argument("--max-tool-calls", type=int, default=20)
    run.add_argument("--max-seconds", type=float, default=30.0)
    run.add_argument("--max-tokens", type=int, default=20_000)
    run.add_argument("--trace-dir", help="write <run>.jsonl and <run>.md here")
    run.add_argument("--backend", choices=["offline", "openai", "anthropic", "compatible"], default="offline")
    run.add_argument("--model", help="explicit model ID for a selected provider")
    run.add_argument("--base-url", help="loopback /v1 endpoint for the compatible backend")
    run.add_argument("--allow-inference", action="store_true", help="permit selected provider I/O")
    run.add_argument("--share-goal", action="store_true", help="send exact goal to the provider")
    run.add_argument("--allow-path", action="append", default=[], help="allow a relative path and share its name with the provider")
    run.add_argument("--verbose", action="store_true", help="stream stage events to stderr")
    run.add_argument("--json", action="store_true", help="print the full result as JSON")
    run.add_argument("--ledger", default=None, help="optional append-only evidence ledger SQLite path")
    run.add_argument("--operation-key", default=None, help="stable idempotency key for the ledger")
    run.add_argument(
        "--acceptance-class",
        choices=[AcceptanceClass.MACHINE_VERIFIABLE, AcceptanceClass.HUMAN_VERIFIABLE, AcceptanceClass.MIXED],
        default=AcceptanceClass.MACHINE_VERIFIABLE,
        help="how derived acceptance is evaluated in the ledger",
    )
    run.add_argument("--auto-propose-evolution", action="store_true", help="record local evolution candidate on failure/friction")

    # inspect-memory ----------------------------------------------------
    mem = sub.add_parser("inspect-memory", help="show memory stats, lessons and recent episodes")
    mem.add_argument("--memory", default=DEFAULT_MEMORY)
    mem.add_argument("--limit", type=int, default=50)
    mem.add_argument("--decay", action="store_true", help="apply exponential forgetting before printing")
    mem.add_argument("--export", metavar="PATH", help="also export the whole store as JSON")
    mem.add_argument("--json", action="store_true")

    # replay ------------------------------------------------------------
    replay = sub.add_parser("replay", help="re-run a stored episode's goal against current memory")
    replay.add_argument("episode_id")
    replay.add_argument("--workspace", default=".", help="sandbox root for the replay")
    replay.add_argument("--memory", default=DEFAULT_MEMORY)
    replay.add_argument("--yes", action="store_true")
    replay.add_argument("--dry-run", action="store_true")
    replay.add_argument("--trace-dir")
    replay.add_argument("--json", action="store_true")

    # benchmark ---------------------------------------------------------
    bench = sub.add_parser("benchmark", help="run the built-in task suite cold-to-warm")
    bench.add_argument("--memory", default=None, help="memory path (default: temporary, discarded)")
    bench.add_argument("--runs", type=int, default=2, help="passes per task (default: 2)")
    bench.add_argument("--workspace-root", default=None, help="where task workspaces are created")
    bench.add_argument("--trace-dir", default=None)
    bench.add_argument("--report", metavar="PATH", help="write the Markdown report to PATH")
    bench.add_argument("--json", action="store_true")

    # hardware ----------------------------------------------------------
    probe = sub.add_parser("npu-readiness", help="offline provider availability; not a hardware benchmark")
    probe.add_argument("--json", action="store_true")

    # tools -------------------------------------------------------------
    sub.add_parser("tools", help="list the registered tools and their risk")

    # ledger ------------------------------------------------------------
    led = sub.add_parser("ledger", help="inspect, verify, reconcile, or back up an evidence ledger")
    led_sub = led.add_subparsers(dest="ledger_cmd", required=True)
    l_verify = led_sub.add_parser("verify", help="verify hash chain integrity")
    l_verify.add_argument("--ledger", required=True)
    l_status = led_sub.add_parser("status", help="derive evidence-based state for a subject")
    l_status.add_argument("--ledger", required=True)
    l_status.add_argument("--subject", required=True)
    l_status.add_argument(
        "--acceptance-class",
        choices=[AcceptanceClass.MACHINE_VERIFIABLE, AcceptanceClass.HUMAN_VERIFIABLE, AcceptanceClass.MIXED],
        default=AcceptanceClass.MACHINE_VERIFIABLE,
    )
    l_rec = led_sub.add_parser("reconcile", help="reconcile a pending/effect-unknown run")
    l_rec.add_argument("--ledger", required=True)
    l_rec.add_argument("--run-id", required=True)
    l_rec.add_argument("--reason", required=True)
    l_rec.add_argument("--key", required=True)
    l_rec.add_argument("--confirm-stopped", action="store_true")
    l_inv = led_sub.add_parser("invalidate", help="invalidate a run")
    l_inv.add_argument("--ledger", required=True)
    l_inv.add_argument("--run-id", required=True)
    l_inv.add_argument("--reason", required=True)
    l_inv.add_argument("--key", required=True)
    l_bak = led_sub.add_parser("backup", help="export a hash-verified JSON backup")
    l_bak.add_argument("--ledger", required=True)
    l_bak.add_argument("--out", required=True)
    l_res = led_sub.add_parser("restore", help="restore a JSON backup into a new ledger path")
    l_res.add_argument("--backup", required=True)
    l_res.add_argument("--out", required=True)

    # evolve ------------------------------------------------------------
    evo = sub.add_parser("evolve", help="inspect recorded evolution candidates")
    evo_sub = evo.add_subparsers(dest="evolve_cmd", required=True)
    e_list = evo_sub.add_parser("list", help="list recorded candidates from a ledger")
    e_list.add_argument("--ledger", required=True)

    return parser


def _verbose_listener(stage: str, event: str, payload: dict[str, Any]) -> None:
    print(f"[{stage}] {event}", file=sys.stderr)


def _parse_context(items: Sequence[str]) -> dict[str, Any]:
    context: dict[str, Any] = {}
    for item in items:
        if "=" not in item:
            raise SystemExit(f"--context expects KEY=VALUE, got: {item}")
        key, value = item.split("=", 1)
        context[key.strip()] = value.strip()
    return context


def _build_kernel(args: argparse.Namespace, memory: MemoryStore) -> MetacogKernel:
    sandbox = Sandbox(args.workspace, allow_write=not getattr(args, "read_only", False))
    policy = GuardrailPolicy(
        max_steps=args.max_steps,
        max_tool_calls=args.max_tool_calls,
        max_seconds=args.max_seconds,
        max_tokens=args.max_tokens,
        dry_run=args.dry_run,
    )
    approver = approve_all if args.yes else (_interactive_approver if sys.stdin.isatty() else deny_all)
    guardrail = Guardrail(policy, sandbox=sandbox, approver=approver)
    listener = _verbose_listener if getattr(args, "verbose", False) else None
    planner = None
    backend_name = getattr(args, "backend", "offline")
    if backend_name != "offline":
        if not args.model or not args.allow_inference:
            raise SystemExit("a provider needs --model and --allow-inference")
        if backend_name == "compatible":
            if not args.base_url:
                raise SystemExit("compatible backend needs --base-url")
            try:
                backend = CompatibleBackend(args.model, base_url=args.base_url)
            except ValueError as exc:
                raise SystemExit(str(exc)) from None
        else:
            if args.base_url:
                raise SystemExit("--base-url is only supported for compatible backend")
            factory = OpenAIBackend if backend_name == "openai" else AnthropicBackend
            backend = factory(args.model)
        try:
            planner = LLMPlanner(backend, policy=LLMPolicy(allow_inference=True,
                share_goal=args.share_goal, allowed_paths=tuple(args.allow_path)))
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
    return MetacogKernel(
        sandbox=sandbox,
        planner=planner,
        tools=default_registry(),
        memory=memory,
        guardrail=guardrail,
        config=KernelConfig(
            max_attempts=args.max_attempts,
            rollback_on_failure=args.rollback_on_failure,
            trace_dir=args.trace_dir,
            ledger_path=getattr(args, "ledger", None),
            acceptance_class=getattr(args, "acceptance_class", AcceptanceClass.MACHINE_VERIFIABLE),
            auto_propose_evolution=getattr(args, "auto_propose_evolution", False),
        ),
        listener=listener,
    )


def _emit_result(result: KernelResult, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return
    print(result.summary())
    if result.critique.reasons:
        print("\ncritic reasons")
        for reason in result.critique.reasons:
            print(f"  - {reason}")
    if result.lessons:
        print("\nnew lessons")
        for lesson in result.lessons:
            print(f"  - [{lesson.kind}] {lesson.key}: {lesson.advice}")
    if result.trace_jsonl:
        print(f"\ntrace    {result.trace_jsonl}")
        print(f"report   {result.trace_markdown}")


def _cmd_run(args: argparse.Namespace) -> int:
    memory = MemoryStore(args.memory)
    try:
        kernel = _build_kernel(args, memory)
        result = kernel.run(
            args.goal,
            _parse_context(args.context),
            operation_key=getattr(args, "operation_key", None),
        )
    except (BackendRefusal, LedgerError) as exc:
        print(f"Run stopped: {exc}", file=sys.stderr)
        return 2
    finally:
        memory.close()
    _emit_result(result, args.json)
    return 0 if result.ok else 1


def _cmd_inspect(args: argparse.Namespace) -> int:
    memory = MemoryStore(args.memory)
    try:
        decayed = removed = 0
        if args.decay:
            decayed = memory.decay()
            removed = memory.forget()
        stats = memory.stats()
        if args.json:
            payload = {
                "stats": stats,
                "lessons": [lesson.to_dict() for lesson in memory.lessons(limit=args.limit)],
                "episodes": [episode.to_dict() for episode in memory.episodes(limit=args.limit)],
                "decayed": decayed,
                "forgotten": removed,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(memory.export_markdown())
            if args.decay:
                print(f"decayed {decayed} lesson(s); forgot {removed} below the weight floor")
        if args.export:
            Path(args.export).write_text(
                json.dumps(memory.export(), ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"exported → {args.export}")
    finally:
        memory.close()
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    memory = MemoryStore(args.memory)
    try:
        episode = memory.get_episode(args.episode_id)
        if episode is None:
            print(f"No episode with id {args.episode_id} in {args.memory}", file=sys.stderr)
            return 2
        sandbox = Sandbox(args.workspace)
        policy = GuardrailPolicy(dry_run=args.dry_run)
        approver = approve_all if args.yes else (_interactive_approver if sys.stdin.isatty() else deny_all)
        kernel = MetacogKernel(
            sandbox=sandbox,
            memory=memory,
            guardrail=Guardrail(policy, sandbox=sandbox, approver=approver),
            config=KernelConfig(trace_dir=args.trace_dir),
        )
        result = kernel.run(episode.goal, dict(episode.context), tags=["replay"])
    finally:
        memory.close()
    _emit_result(result, args.json)
    return 0 if result.ok else 1


def _cmd_benchmark(args: argparse.Namespace) -> int:
    report = run_benchmark(
        memory_path=args.memory,
        runs=args.runs,
        workspace_root=args.workspace_root,
        trace_dir=args.trace_dir,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_benchmark(report))
    if args.report:
        Path(args.report).write_text(render_benchmark(report), encoding="utf-8")
        print(f"report → {args.report}", file=sys.stderr if args.json else sys.stdout)
    failed = [
        entry
        for task in report["tasks"]
        for entry in task["passes"]
        if entry["outcome"] == "failure"
    ]
    return 0 if not failed else 1


def _cmd_tools() -> int:
    print(default_registry().describe())
    return 0


def _cmd_ledger(args: argparse.Namespace) -> int:
    if args.ledger_cmd == "restore":
        out = EvidenceLedger.restore(args.backup, args.out)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    with EvidenceLedger(args.ledger) as ledger:
        if args.ledger_cmd == "verify":
            out = ledger.verify_integrity()
        elif args.ledger_cmd == "status":
            out = ledger.derive_state(args.subject, acceptance_class=args.acceptance_class)
        elif args.ledger_cmd == "reconcile":
            ev = ledger.note_run(
                run_id=args.run_id,
                reason=args.reason,
                operation_key=args.key,
                reconcile=True,
                confirm_stopped=args.confirm_stopped,
            )
            out = ev.to_dict()
        elif args.ledger_cmd == "invalidate":
            ev = ledger.note_run(
                run_id=args.run_id,
                reason=args.reason,
                operation_key=args.key,
                reconcile=False,
            )
            out = ev.to_dict()
        elif args.ledger_cmd == "backup":
            out = ledger.backup(args.out)
        else:
            return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_evolve(args: argparse.Namespace) -> int:
    with EvidenceLedger(args.ledger) as ledger:
        events = ledger.read_events()
        candidates = [e.payload["candidate"] for e in events if e.kind == "candidate_recorded"]
        promotions = [e.payload for e in events if e.kind == "candidate_promoted"]
        print(json.dumps({"candidates": candidates, "promotions": promotions}, ensure_ascii=False, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "inspect-memory":
            return _cmd_inspect(args)
        if args.command == "replay":
            return _cmd_replay(args)
        if args.command == "benchmark":
            return _cmd_benchmark(args)
        if args.command == "npu-readiness":
            result = npu_readiness()
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print("NPU runtime readiness (availability only; actual hardware NOT verified)")
                print("Provider names: " + (", ".join(result["available_providers"]) or "none"))
                print("Hardware execution verified: false")
            return 0
        if args.command == "tools":
            return _cmd_tools()
        if args.command == "ledger":
            return _cmd_ledger(args)
        if args.command == "evolve":
            return _cmd_evolve(args)
    except LedgerError as exc:
        print(f"Ledger error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
