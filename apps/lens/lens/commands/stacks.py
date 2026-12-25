"""``llmd stacks``: the guides of a source, or one guide's variables and what it applies."""

from __future__ import annotations

import argparse

from .. import catalog, companions, guides
from ..errors import NotFoundError
from . import Context, Handler, add_source_arguments, parse_variables


def register(commands: argparse._SubParsersAction) -> dict[str, Handler]:
    parser = commands.add_parser(
        "stacks", help="list the guides and kustomize stacks of a source, or show a guide (no cluster access)"
    )
    parser.add_argument(
        "prefix",
        nargs="?",
        default="",
        help="a guide (guides/optimized-baseline, or the end of its path) to show its variables, or a path to "
        "list the stacks below",
    )
    parser.add_argument(
        "--var",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="with a guide: the variables to follow its steps with (repeatable)",
    )
    parser.add_argument(
        "--companions",
        default="",
        metavar="NAMESPACE",
        help="instead, list what the source's companion templates (`llmd sources add --companion`) name for "
        "the stack given as PREFIX in NAMESPACE",
    )
    add_source_arguments(parser)
    return {"stacks": command_stacks}


def command_stacks(ctx: Context) -> int:
    source = ctx.source()
    prefix = ctx.args.prefix.strip("/")
    stacks = catalog.source_stacks(source, ctx.runner)
    if ctx.args.companions:
        return _show_companions(ctx, catalog.find_stack(source, prefix, listed=stacks), ctx.args.companions)
    stack = None
    if prefix:
        try:
            found = catalog.find_stack(source, prefix, listed=stacks)
            stack = found if found.kind == "guide" else None
        except NotFoundError:
            stack = None
    if stack is not None:
        return _show_guide(ctx, stack, parse_variables(ctx.args.var))
    stacks = [item for item in stacks if not prefix or item.id == prefix or item.id.startswith(prefix + "/")]
    listed = {kind: [item for item in stacks if item.kind == kind] for kind in ("guide", "kustomize")}
    if ctx.args.output != "text":
        ctx.emit(
            {
                "source": source.describe(),
                "guides": [item.id for item in listed["guide"]],
                "kustomize": [item.id for item in listed["kustomize"]],
            }
        )
        return 0
    revision = f" @ {source.revision[:12]}" if source.revision else ""
    print(f"{source.name}{revision}{' (dirty)' if source.dirty else ''}")
    for kind, title in (("guide", "Guides"), ("kustomize", "Kustomize directories")):
        print(f"\n{title} ({len(listed[kind])})")
        for item in listed[kind]:
            print(f"  {item.id:<56} instance name {catalog.default_name(item)}")
    print("\nA guide's variables and steps: llmd stacks GUIDE")
    return 0


def _show_guide(ctx: Context, stack: catalog.Stack, variables: dict[str, str]) -> int:
    guide = guides.load_guide(stack.path, stack.id)
    followed = guides.follow(
        guide, stack.source.root, namespace="NAMESPACE", overrides=variables, selected_from=stack.selected_from
    )
    root = stack.source.root
    summary = {
        "stack": stack.id,
        "name": guide.name,
        "variables": guide.variables(),
        "support": guide.support(),
        "applies": [guides.describe_unit(unit, root) for unit in followed.units],
        "steps": followed.steps,
        "findings": [finding.as_dict() for finding in followed.findings],
    }
    if ctx.args.output != "text":
        ctx.emit(summary)
        return 0
    print(f"Guide {stack.id} ({guide.name})")
    print("\nVariables (--var NAME=VALUE)")
    for item in summary["variables"]:
        if item["name"] in guides.FIXED or item["name"] == "GUIDE_NAME":
            continue
        values = f"  one of: {', '.join(item['values'])}" if item.get("values") else ""
        default = "(sensitive)" if item.get("sensitive") else item["default"] or '""'
        print(f"  {item['name']:<22} {default}{values}")
    if summary["support"]:
        print("\nSupport (accelerator: model server status)")
        for accelerator, engines in summary["support"].items():
            cells = ", ".join(f"{engine} {status}" for engine, status in engines.items())
            print(f"  {accelerator:<22} {cells}")
    print("\nApplies, with these variables")
    for item in summary["applies"]:
        print(f"  {item}")
    for finding in followed.findings:
        print(f"  {finding.severity.upper():<8} {finding.message}")
        if finding.hint:
            print(f"           hint: {finding.hint}")
    chosen = "".join(f" --var {name}={value}" for name, value in variables.items())
    print(f"\nPlan it: llmd plan {stack.selected_from or stack.id} -n NAMESPACE{chosen}")
    return 0


def _show_companions(ctx: Context, stack: catalog.Stack, namespace: str) -> int:
    found = companions.for_stack(stack, ctx.runner, namespace)
    if ctx.args.output != "text":
        ctx.emit(
            {
                "stack": stack.id,
                "namespace": namespace,
                "companions": [item.describe() for item in found.chosen],
                "ambiguous": [[item.describe() for item in tied] for tied in found.ambiguous],
            }
        )
        return 0
    templates = stack.source.layout.companions
    if not templates:
        print(f"Source {stack.source.name} has no companion templates (`llmd sources add --companion`).")
        return 0
    print(f"Companions of {stack.id} in {namespace} ({len(found.chosen)})")
    for item in found.chosen:
        print(f"  {item.path:<56} instance name {item.instance()}")
    for tied in found.ambiguous:
        print(f"  {tied[0].template} matches several paths: {', '.join(item.path for item in tied)}")
    return 0
