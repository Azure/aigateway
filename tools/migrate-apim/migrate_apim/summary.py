"""Readable summaries of an inventory, a plan, and one plan item."""

from __future__ import annotations

import json
import re
import shlex
import textwrap
from typing import Any

# The `kind` each artifact declares. `summary` dispatches on it rather than
# assuming an inventory: handed a plan it used to render `0 model providers,
# 0 APIs on the service` and exit 0, which is a confident report of an empty
# APIM instance and the easiest wrong answer in the tool to believe.
INVENTORY_KIND = "apimAiInventory"
PLAN_KIND = "apimMigrationPlan"
JOURNAL_KIND = "apimMigrationJournal"


def render(document: dict[str, Any], *, fmt: str = "text") -> str:
    lines: list[str] = []
    service = document.get("service") or {}
    collection = document.get("collection") or {}
    assets = document.get("assets") or {}

    heading = "## " if fmt == "markdown" else ""
    bullet = "- " if fmt == "markdown" else "  "

    lines.append(f"{heading}APIM AI inventory: {service.get('name')}")
    lines.append(
        f"{bullet}{service.get('resourceId')}"
    )
    sku = (service.get("sku") or {}).get("name")
    lines.append(
        f"{bullet}sku {sku}, region {service.get('location')}, "
        f"vnet {service.get('virtualNetworkType')}, identity {(service.get('identity') or {}).get('type') or 'none'}"
    )
    lines.append(
        f"{bullet}collected {collection.get('completedAt')} in {collection.get('requestCount')} ARM reads"
    )
    lines.append("")

    lines.append(f"{heading}Assets")
    for family, label in (
        ("modelProviders", "model providers"),
        ("models", "model APIs"),
        ("mcpServers", "MCP servers"),
        ("agents", "A2A agents"),
    ):
        items = assets.get(family) or []
        lines.append(f"{bullet}{len(items)} {label}")
        for item in items:
            detection = item.get("detection") or {}
            detail = _asset_detail(family, item)
            name = (item.get("source") or {}).get("name") or item.get("id")
            marker = (
                f"[{item.get('pattern')}, confidence={detection.get('confidence')}]"
                if detection
                else f"[{item.get('providerKind')}]"
            )
            lines.append(
                f"{'  - ' if fmt == 'markdown' else '      '}{name} {marker}"
                + (f" {detail}" if detail else "")
            )
    # Counted off `apim.apis`, which holds every API whichever way it went, so
    # the two numbers add up to the one APIM would report. Counting the excluded
    # alone left "excluded out of how many" for the reader to work out.
    apis = (document.get("apim") or {}).get("apis") or []
    excluded = [api for api in apis if api.get("excludedReason")]
    reasons: dict[str, int] = {}
    for api in excluded:
        reasons[api["excludedReason"]] = reasons.get(api["excludedReason"], 0) + 1
    lines.append(
        f"{bullet}{len(apis)} APIs on the service, {len(apis) - len(excluded)} inventoried, "
        f"{len(excluded)} not"
    )
    for reason, count in sorted(reasons.items()):
        lines.append(f"{'  - ' if fmt == 'markdown' else '      '}{reason}: {count}")
    lines.append("")

    secrets = document.get("secrets") or []
    retrievable = sum(1 for secret in secrets if secret.get("retrievable"))
    lines.append(f"{heading}Secrets")
    lines.append(
        f"{bullet}{len(secrets)} references, {retrievable} retrievable automatically, "
        f"{len(secrets) - retrievable} needing manual re-provisioning"
    )
    by_class: dict[str, int] = {}
    for secret in secrets:
        by_class[secret.get("class", "unknown")] = by_class.get(secret.get("class", "unknown"), 0) + 1
    for name, count in sorted(by_class.items()):
        lines.append(f"{'  - ' if fmt == 'markdown' else '      '}{name}: {count}")
    lines.append("")

    policies = (document.get("apim") or {}).get("policies") or []
    elements = sum((policy.get("stats") or {}).get("elementCount", 0) for policy in policies)
    expressions = sum(len(policy.get("expressions") or []) for policy in policies)
    families: dict[str, int] = {}
    for policy in policies:
        for element in policy.get("elements") or []:
            families[element["family"]] = families.get(element["family"], 0) + 1
    lines.append(f"{heading}Policy surface")
    lines.append(
        f"{bullet}{len(policies)} documents, {elements} elements, {expressions} distinct policy expressions"
    )
    top = sorted(families.items(), key=lambda item: (-item[1], item[0]))[:8]
    if top:
        lines.append(
            f"{bullet}top families: " + ", ".join(f"{name} ({count})" for name, count in top)
        )
    lines.append("")

    warnings = collection.get("warnings") or []
    failures = [entry for entry in (collection.get("coverage") or []) if entry.get("status") == "failed"]
    if warnings or failures:
        lines.append(f"{heading}Gaps in collection")
        for entry in failures:
            lines.append(f"{bullet}{entry['collection']} @ {entry['scope']}: {entry['error']}")
        for warning in warnings:
            lines.append(f"{bullet}{warning.get('code')}: {warning.get('message') or warning.get('error')}")
    return "\n".join(lines)


def unsettled_items(document: dict[str, Any]) -> list[dict[str, Any]]:
    """The items still waiting on the operator.

    `stale` sits with `needs-decision` because it is one: the item was settled
    once, against facts that have since moved, so the answer has to be given
    again. Both views ask this through here, so the short list and the detail
    cannot come to different conclusions about what is still open.
    """
    return [
        item for item in document.get("items") or []
        if item.get("status") in {"needs-decision", "stale"}
    ]


def item_label(item: dict[str, Any]) -> str:
    """The asset and the question asked about it: how every view names an item.

    One API raises six items, so the asset alone does not identify one and the
    aspect alone does not either. Both views print this and neither prints the
    id, which for a policy item is `item:policy/da79943af481` -- a hash of the
    element and the rule that answered it, and nothing a reader could have seen
    before asking for it.

    It lives here because `select_items` matches on it. A second spelling of
    the label somewhere else would drift from this one, and the moment it did,
    the line the reader is looking at would stop being the line they can ask
    about -- which is the defect this function exists to make impossible.
    """
    source = item.get("source") or {}
    return "/".join(filter(None, [source.get("assetId") or source.get("assetKind"),
                                  source.get("aspect")]))


def _plan_header(document: dict[str, Any], *, fmt: str) -> list[str]:
    """Which plan this is, and what it was planned against.

    Printed above the detail as well as above the short view: an agent asking
    about one item still has to know whether the catalog it was planned against
    is the extension that will run the commands.
    """
    summary = document.get("summary") or {}
    source = document.get("source") or {}
    target = document.get("target") or {}
    bullet = "- " if fmt == "markdown" else "  "
    heading = "## " if fmt == "markdown" else ""

    lines = [f"{heading}Migration plan: {source.get('name')}"]
    caps = target.get("capabilities") or {}
    # "against CLI <documented version>" read as a statement about the
    # installed extension and was a statement about the catalog. They are
    # routinely different, and only one of them is going to run the commands.
    if caps.get("probed"):
        installed = caps.get("installedVersion") or "unknown"
        provenance = f"catalog {caps.get('cliVersion')}, installed {installed} (probed)"
    else:
        provenance = f"catalog {caps.get('cliVersion')} (declared, installed CLI not probed)"
    lines.append(f"{bullet}{summary.get('total')} items against {provenance}")
    by_status = summary.get("byStatus") or {}
    lines.append(
        f"{bullet}" + ", ".join(f"{count} {status}" for status, count in sorted(by_status.items()))
    )
    lines.append("")
    return lines


def _gaps_block(document: dict[str, Any], *, fmt: str) -> list[str]:
    """Work an item commits to that the plan does not produce.

    Bad news belongs in every view that could be read as a verdict on the plan.
    Reported only inside the file, a gap leaves the reader with a clean bill of
    health for a plan that will not carry out part of what it was asked to.
    """
    gaps = document.get("plannerGaps") or []
    if not gaps:
        return []
    bullet = "- " if fmt == "markdown" else "  "
    heading = "## " if fmt == "markdown" else ""
    lines = [f"{heading}Will not happen as planned ({len(gaps)})"]
    for entry in gaps:
        lines.append(f"{bullet}{entry.get('id')}: {entry.get('gap')}")
    lines.append("")
    return lines


def _orphans_block(document: dict[str, Any], *, fmt: str) -> list[str]:
    """Decisions carried forward onto items this plan no longer raises."""
    orphaned = document.get("orphanedDecisions") or []
    if not orphaned:
        return []
    bullet = "- " if fmt == "markdown" else "  "
    heading = "## " if fmt == "markdown" else ""
    lines = [f"{heading}Settled decisions with no item ({len(orphaned)})"]
    for entry in orphaned:
        lines.append(f"{bullet}{entry.get('id')}: {entry.get('decision')}")
    lines.append("")
    return lines


def render_plan(document: dict[str, Any], *, fmt: str = "text") -> str:
    """A readable view of the plan, grouped by what still needs deciding."""
    summary = document.get("summary") or {}
    bullet = "- " if fmt == "markdown" else "  "
    heading = "## " if fmt == "markdown" else ""

    lines = _plan_header(document, fmt=fmt)

    unsettled = unsettled_items(document)
    lines.append(f"{heading}Needs a decision ({len(unsettled)}, {summary.get('blocking')} blocking)")
    for kind, count in (summary.get("byKind") or {}).items():
        lines.append(f"{bullet}{kind}: {count}")
    for item in unsettled:
        flag = "!" if item.get("blocking") else " "
        # The asset and the question asked about it. One API raises six, and
        # the line used to name only the asset -- which was readable only
        # because `kind` was a label per question (`reduce-surface` was the
        # published surface and nothing else). `kind` now says how the item is
        # answered, so the question has to be named where it is asked.
        asset = item_label(item)
        options = "/".join(option["value"] for option in item.get("options") or [])
        # Some items deliberately propose nothing: a read that failed, or a
        # fragment nobody could open, offers no recommended choice because
        # nothing is known about what choosing would cost. Printing
        # `proposal=None` made that read as a defect in the plan.
        proposal = (f" -> proposal={item['proposal']}" if item.get("proposal")
                    else " -> no proposal")
        lines.append(
            f"{'  - ' if fmt == 'markdown' else '    '}{flag} [{item.get('kind')}] {asset}"
            + proposal
            + (f" of {options}" if options else "")
        )
        if item.get("status") == "stale":
            lines.append(f"{'      ' if fmt != 'markdown' else '    '}stale: {item.get('staleReason')}")
    lines.append("")

    # Separated, because "ready to execute" is a promise about what `apply` will
    # do. An item this tool has no builder for is ready in every other sense and
    # will still be sitting there, unapplied, when the last phase reports done.
    # Settled items count here whether they arrived ready or were adapted into it.
    by_hand = [item for item in document.get("items") or [] if item.get("appliedByHand")]
    ready = [item for item in document.get("items") or []
             if item.get("status") == "ready" and not item.get("appliedByHand")]
    lines.append(f"{heading}Ready to execute ({len(ready)})")
    for item in ready[:12]:
        lines.append(
            f"{'  - ' if fmt == 'markdown' else '    '}{item.get('capabilityId')}: "
            f"{_item_source(item)}"
        )
    if len(ready) > 12:
        lines.append(f"{'  - ' if fmt == 'markdown' else '    '}... and {len(ready) - 12} more")
    lines.append("")

    if by_hand:
        lines.append(f"{heading}Applied by hand ({len(by_hand)})")
        lines.append(
            f"{bullet}The gateway and the installed CLI support these; `apply` has no builder for "
            "them, so it will run no step and report the phase as `by hand`."
        )
        for item in by_hand:
            command = (item.get("appliedByHand") or {}).get("command") or "no command recorded"
            lines.append(
                f"{'  - ' if fmt == 'markdown' else '    '}{item.get('capabilityId')}: "
                f"{_item_source(item)} -> {command}"
            )
        lines.append("")

    lines += _gaps_block(document, fmt=fmt)

    unsupplied = [item for item in document.get("items") or [] if item.get("needsFact")]
    if unsupplied:
        lines.append(f"{heading}Settled, but missing a fact ({len(unsupplied)})")
        for item in unsupplied:
            fact = item["needsFact"]
            lines.append(f"{bullet}{item['id']}: {fact['what']} -- {fact['how']}")
        lines.append("")

    lines += _orphans_block(document, fmt=fmt)

    prerequisites = document.get("prerequisites") or []
    if prerequisites:
        lines.append(f"{heading}Manual prerequisites ({len(prerequisites)})")
        for entry in prerequisites:
            lines.append(f"{bullet}[{entry.get('owner')}] {entry.get('summary')}")
    return "\n".join(lines)


def select_items(
    document: dict[str, Any], tokens: list[str] | tuple[str, ...] = (), *, unsettled: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Pick the items to explain, and say what could not be picked.

    A token is an item id, the label the short view prints, or any fragment
    naming exactly one of either. Whoever is reading the short view has the
    asset and the aspect in front of them and not the id, and making them
    reconstruct `item:telemetry/destination` from `telemetry/destination` is
    how this ends up back at a `python3 -c` one liner. Matching the id alone
    was worse than that for a policy item, where the id is a hash: the reader
    had `policy/set-header` on the page and no way at all to turn it into
    `item:policy/da79943af481`, so the one view that could name the item was
    the one view that could not ask about it.

    Id and label are searched together rather than in turn. A token inside one
    item's id and inside another's label names two items, and preferring the id
    would answer about one of them without saying the other was there --
    quietly, to a reader who typed what they read and got back something else.
    Ambiguity is reported instead: answering about one of four matches would
    answer about an item nobody asked after.
    """
    items = document.get("items") or []
    chosen: list[dict[str, Any]] = []
    problems: list[str] = []
    for token in tokens:
        exact: list[dict[str, Any]] = []
        partial: list[dict[str, Any]] = []
        for item in items:
            # A whole id or a whole label wins over being a fragment of a
            # longer one, so an item whose name sits inside another's is still
            # askable by the name it is actually printed under.
            names = [name for name in (item.get("id"), item_label(item)) if name]
            if token in names:
                exact.append(item)
            elif any(token in name for name in names):
                partial.append(item)
        matches = exact or partial
        if not matches:
            problems.append(
                f"no plan item matches {token!r}; `summary <plan>` lists what the plan holds"
            )
        elif len(matches) > 1:
            # Named by both, because the reader asked by one of them and has to
            # choose by the other. A list of `item:policy/<hash>` settles
            # nothing for somebody who typed `llm` off the short view, and ids
            # are printed nowhere else -- so this is where they earn their place.
            named = ", ".join(f"{item['id']} ({item_label(item)})" for item in matches)
            problems.append(f"{token!r} matches {len(matches)} items: {named}")
        else:
            chosen += matches
    if unsettled:
        chosen += unsettled_items(document)
    # One item named twice -- by id and by being unsettled -- is still one item,
    # and printing its evidence twice is the kind of noise that sends a reader
    # looking for a shorter way to ask.
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in chosen:
        if item.get("id") not in seen:
            seen.add(item.get("id"))
            unique.append(item)
    return unique, problems


def render_items(
    document: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    unsettled: bool = False,
    fmt: str = "text",
) -> str:
    """Every item in full: the question, what each answer costs, and the proposal.

    This is the view whoever drives the migration needs in order to put an item
    to the operator, and it did not exist as a command -- so each session read
    `plan.json` with its own ad hoc one liner, once for the options, again for
    the proposal, again for the item somebody asked about, differently each
    time and never showing the flags that say an item is not a question at all.
    """
    heading = "## " if fmt == "markdown" else ""
    gaps = {entry.get("id"): entry.get("gap") for entry in document.get("plannerGaps") or []}

    lines = _plan_header(document, fmt=fmt)
    # Named for what was asked, because the heading is the claim the reader
    # carries away: "Unsettled items (0)" answers §2, while "Plan items (0)"
    # over a plan with four open decisions would be a lie about the plan.
    settled_too = any(item.get("status") not in {"needs-decision", "stale"} for item in items)
    title = "Unsettled items" if unsettled and not settled_too else "Plan items"
    lines.append(f"{heading}{title} ({len(items)})")
    if not items:
        # Said as what it is, not as "nothing found". On a plan that is fully
        # settled this is the answer §2 ends on, and the next step is `apply`.
        lines.append(
            "  Nothing is waiting on a decision." if unsettled
            else "  Nothing selected."
        )
    lines.append("")
    for item in items:
        lines += _render_item(item, gap=gaps.get(item.get("id")), fmt=fmt)
        lines.append("")

    # An empty unsettled list is not permission to apply. A planner gap or an
    # orphaned decision blocks the run and is raised nowhere on the items, so a
    # view that omitted them would read as "settled, go ahead" while `apply`
    # refuses.
    lines += _gaps_block(document, fmt=fmt)
    lines += _orphans_block(document, fmt=fmt)
    return "\n".join(lines).rstrip()


# Flags that change what an item is, rather than what it says. Mistaking one of
# these for an operator decision is the specific error worth preventing here:
# the first three are defects in this tool or unknowns in the collection, and
# putting them to an operator as a choice buries engineering work under an
# answer. The last two are real decisions asked on a false premise -- "the
# target cannot do this" when the target can.
_NOT_A_QUESTION = "not a question"
_ASK_DIFFERENTLY = "ask it differently"


def _item_flags(item: dict[str, Any], gap: str | None) -> list[tuple[str, str, str]]:
    """(marker, label, what it means for the asking), for each flag the item carries."""
    found: list[tuple[str, str, str]] = []
    if item.get("rulesGap"):
        found.append((
            _NOT_A_QUESTION, "rulesGap",
            f"{item['rulesGap']} Fix `capabilities/rules.json` rather than asking the "
            "operator to choose between generic options.",
        ))
    if item.get("cannotAccept"):
        found.append((
            _NOT_A_QUESTION, "cannotAccept",
            "A control-plane read failed, so this is an unknown and not an absence. It cannot "
            "be closed by accepting a loss: re-collect with the access it needs, or have the "
            "operator state what is there.",
        ))
    if gap:
        found.append((
            _NOT_A_QUESTION, "plannerGap",
            f"{gap} The plan commits to work it does not produce, which blocks `apply`. Read it "
            "as a bug report against this tool; settling the item another way discards the work "
            "rather than doing it.",
        ))
    if (item.get("evidence") or {}).get("targetSupports"):
        found.append((
            _ASK_DIFFERENTLY, "evidence.targetSupports",
            "The gateway supports this and the installed CLI cannot author it. Say so: \"the "
            "gateway does this, we cannot configure it from here\" is a different decision from "
            "\"the target cannot do this\", and usually ends in a line in the final report "
            "telling the operator what to set by hand.",
        ))
    if item.get("appliedByHand"):
        command = (item["appliedByHand"] or {}).get("command") or "no command recorded"
        found.append((
            _ASK_DIFFERENTLY, "appliedByHand",
            f"`apply` runs no step for this; the operator configures it themselves with "
            f"`{command}`. The decision is still worth recording -- it is about how they will "
            "do it, and the item must never be reported as migrated.",
        ))
    return found


def _render_item(item: dict[str, Any], *, gap: str | None = None, fmt: str = "text") -> list[str]:
    """One item, in the order somebody asking about it needs to read it."""
    flags = _item_flags(item, gap)
    markers = sorted({marker for marker, _, _ in flags})
    asked = item_label(item)

    if fmt == "markdown":
        lines = [f"### {item.get('id')}" + (f" -- {', '.join(markers)}" if markers else ""), ""]
    else:
        lines = [f"{item.get('id')}" + (f"  [{', '.join(markers)}]" if markers else "")]

    state = [item.get("status")]
    if item.get("blocking"):
        state.append("blocking")
    lines += _field("status", ", ".join(filter(None, state)), fmt=fmt)
    # `kind` says only whether the answer is a pick or a form, so the question
    # itself has to be named where it is asked: the asset and the aspect.
    answered = {"choose": "choose one of the options below",
                "supply": "supply the data the answer carries"}.get(item.get("kind"))
    lines += _field("asks", asked + (f" -- {answered}" if answered else ""), fmt=fmt)
    lines += _field(
        "maps to",
        f"{item.get('verdict')} -> {item.get('capabilityId') or 'no capability'}", fmt=fmt,
    )
    lines += _field("why", item.get("rationale") or "", fmt=fmt)

    options = item.get("options") or []
    if options:
        lines += _list("options", [
            (f"{option.get('value')}"
             + (" (proposed)" if option.get("value") == item.get("proposal") else "")
             + (f" -- {option['consequence']}" if option.get("consequence") else ""))
            for option in options
        ], fmt=fmt)
    elif item.get("proposal") is not None:
        lines += _field("proposal", _scalar(item["proposal"]), fmt=fmt)
    if options and item.get("proposal") is None:
        # Some items deliberately propose nothing: a read that failed, or a
        # fragment nobody could open, knows nothing about what choosing costs.
        # Silence there read as an item whose proposal had gone missing.
        lines += _field("proposal", "none -- nothing is known about what choosing would cost",
                        fmt=fmt)

    if item.get("decision") is not None:
        decided = _scalar(item["decision"])
        if item.get("decidedAt"):
            decided += f" (settled {item['decidedAt']})"
        lines += _field("decision", decided, fmt=fmt)
    if item.get("staleReason"):
        lines += _field("stale", item["staleReason"], fmt=fmt)
    if item.get("needsFact"):
        fact = item["needsFact"]
        lines += _field(
            "needs a fact",
            f"{fact.get('what')} -- {fact.get('how')}. Settled as it stands, the plan shapes no "
            "object and the phase reports nothing wrong.",
            fmt=fmt,
        )
    if item.get("capabilityUnavailable"):
        lines += _field(
            "cli",
            "The catalog declares this capability and the installed extension does not expose "
            "it. A limit of the local CLI, not of the target.",
            fmt=fmt,
        )
    if item.get("unmappedAttributes"):
        lines += _field(
            "left behind", ", ".join(item["unmappedAttributes"])
            + " -- the target has no field for these; applying this carries the rest.", fmt=fmt,
        )
    if item.get("capabilityLimitations"):
        lines += _list("limits", item["capabilityLimitations"], fmt=fmt)

    for marker in (_NOT_A_QUESTION, _ASK_DIFFERENTLY):
        entries = [(label, text) for mark, label, text in flags if mark == marker]
        if entries:
            lines += _list(marker, [f"{label}: {text}" for label, text in entries], fmt=fmt)

    # The source facts behind the item, so the proposal can be checked without
    # re-reading the inventory -- which is the other half of what the one liners
    # were digging out. Printed whole: truncating evidence is what sends the
    # reader back to `json.load`.
    if item.get("evidence"):
        lines += _block("evidence", item["evidence"], fmt=fmt)
    return lines


_LABEL = 13


def _wrap(value: str, width: int) -> list[str]:
    """Wrap prose without taking anything apart that has to be copied whole.

    `break_on_hyphens` is on by default and split `--foundry-subscription`
    across two lines, which is a flag the reader is meant to go and type. A
    backticked span is held together for the same reason: `az aigateway model
    policy set` is four words and one command, and this view exists so that
    nobody has to reassemble what the plan already says.
    """
    held = re.sub(r"`[^`]*`", lambda m: m.group(0).replace(" ", "\x00"), value)
    wrapped = textwrap.wrap(
        held, width=width, break_on_hyphens=False, break_long_words=False,
    ) or [""]
    return [line.replace("\x00", " ") for line in wrapped]


def _field(label: str, value: str, *, fmt: str) -> list[str]:
    """One labelled line, wrapped so a long rationale stays readable."""
    if fmt == "markdown":
        return [f"- **{label}**: {value}"]
    body = _wrap(value, 96)
    pad = " " * (2 + _LABEL)
    return [f"  {label:<{_LABEL}}{body[0]}"] + [f"{pad}{line}" for line in body[1:]]


def _list(label: str, values: list[str], *, fmt: str) -> list[str]:
    """A labelled list, one entry per bullet."""
    if fmt == "markdown":
        return [f"- **{label}**:"] + [f"  - {value}" for value in values]
    lines = [f"  {label}"]
    for value in values:
        body = _wrap(value, 92)
        lines.append(f"    - {body[0]}")
        lines += [f"      {line}" for line in body[1:]]
    return lines


def _block(label: str, value: Any, *, fmt: str) -> list[str]:
    """A nested structure, printed whole rather than flattened or cut."""
    rendered = json.dumps(value, indent=2, sort_keys=True, default=str).splitlines()
    if fmt == "markdown":
        return [f"- **{label}**:", "", "  ```json"] + [f"  {line}" for line in rendered] \
            + ["  ```", ""]
    return [f"  {label}"] + [f"    {line}" for line in rendered]


def _scalar(value: Any) -> str:
    """A decision or a proposal, which is a bare string or an object carrying one."""
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)


def _item_source(item: dict[str, Any]) -> str:
    """What this item is about, in one phrase.

    A policy or an identity item has no asset id -- printing the `None` it holds
    said less than the kind of thing it is.
    """
    source = item.get("source") or {}
    return f"{source.get('assetId') or source.get('assetKind')} [{source.get('aspect')}]"


def _asset_detail(family: str, item: dict[str, Any]) -> str:
    if family == "modelProviders":
        models = item.get("models") or {}
        referenced = item.get("referencedBy") or {}
        resolved = len(models.get("resolved") or [])
        return (
            f"endpoint={item.get('endpoint')} auth={(item.get('auth') or {}).get('mode')} "
            f"models={resolved if resolved else models.get('status')} "
            f"refs={len(referenced.get('apis') or [])} apis/{len(referenced.get('policies') or [])} policies"
        )
    if family == "models":
        provider = item.get("provider") or {}
        models = item.get("models") or {}
        resolved = len(models.get("resolved") or [])
        return (
            f"provider={provider.get('kind')} auth={(provider.get('auth') or {}).get('mode')} "
            f"models={resolved if resolved else models.get('status')}"
        )
    if family == "mcpServers":
        return f"tools={item.get('toolCount')} upstream={len(item.get('upstream') or [])}"
    if family == "agents":
        hosting = item.get("hosting") or {}
        upstream = (item.get("upstream") or [{}])[0]
        return (
            f"agent={(item.get('agent') or {}).get('id')} hosting={hosting.get('kind')}"
            + (f"/{hosting.get('project')}" if hosting.get("project") else "")
            + f" upstream={upstream.get('url') or 'unresolved'}"
        )
    return ""


def phases_remaining(journal: dict[str, Any], steps: list[Any]) -> list[str]:
    """Phases with steps still to run -- the question `--next-phase` asks.

    Written-but-unconfirmed counts as run, matching `Executor.phase_complete`:
    the tool will not hand that phase back, so calling it remaining would name
    work nobody can do.
    """
    from .apply import PHASES

    done_ids = {e["itemId"] for e in journal.get("steps") or []
                if e.get("status") in {"verified", "unverified"}}
    out = []
    for name in PHASES:
        ids = {getattr(step, "item_id", None) for step in steps
               if getattr(step, "phase", None) == name}
        if ids and not ids <= done_ids:
            out.append(name)
    return out


def render_verify(journal: dict[str, Any], plan: dict[str, Any] | None = None) -> list[str]:
    """What to do when the phases are done: go and look at it.

    Every check this tool makes is a management read-back, so the end of a run
    is the point where somebody has to open the gateway and see it. Printed
    with the link already built, because the one thing an operator will not do
    is assemble a URL out of a resource id by hand.

    "No phases remain" is not "everything in the plan happened". A phase whose
    content has no builder here has no steps, so the run passes over it and
    ends -- with that work never applied by anyone. It is named here, above the
    link, or the closing lines of a run read as a migration that finished.
    """
    from .apply import unperformable_for
    from .ids import PORTAL, portal_url

    lines: list[str] = []

    # A decision that named work the plan could not shape. The phase ran, had
    # nothing to do, and said so only by being quiet -- which is how a run ends
    # with "no phases remain" and no telemetry exporter anywhere.
    unsupplied = [item for item in (plan or {}).get("items") or [] if item.get("needsFact")]
    if unsupplied:
        lines.append(
            f"{len(unsupplied)} item(s) were settled without the fact needed to apply them, so "
            "nothing was created for them:"
        )
        for item in unsupplied:
            lines.append(f"  {item['id']}: {item['needsFact']['what']}")
        lines += ["Settle the fact on the item and re-run the phase.", ""]

    # Grants outside this resource provider. The gateway builds cleanly without
    # them and then serves nothing, so an unacknowledged one belongs in the
    # closing lines rather than only in the preflight somebody read first.
    outstanding = [
        entry for entry in (plan or {}).get("prerequisites") or []
        if entry["id"] not in (journal.get("acknowledged") or [])
    ]
    if outstanding:
        lines.append(
            f"{len(outstanding)} prerequisite(s) outside this tool were never acknowledged:"
        )
        for entry in outstanding:
            lines.append(f"  [{entry.get('owner')}] {entry['id']}: {entry.get('summary')}")
        lines += [
            "Until they are done the gateway reads as configured and does not serve traffic.",
            "",
        ]

    manual = unperformable_for(plan) if plan else []
    if manual:
        by_phase: dict[str, int] = {}
        for entry in manual:
            by_phase[entry["phase"]] = by_phase.get(entry["phase"], 0) + 1
        where = ", ".join(f"{phase} ({count})" for phase, count in by_phase.items())
        lines += [
            f"{len(manual)} item(s) in this plan have no builder here and were not applied: "
            f"{where}.",
            "They are absent from the gateway until someone configures them by hand.",
            "",
        ]
    url = portal_url(journal.get("target"))
    return lines + [
        "These objects exist. Whether the gateway serves traffic is a separate question:",
        "every check above is a management read-back, not a call through the gateway.",
        "Open it and see what the run provisioned:",
        f"  {url}" if url else f"  {PORTAL}   (then select the gateway in the top bar)",
    ]


def quoted(argv: list[str]) -> str:
    """An argv list as one shell line, quoting only the words that need it.

    Display only: every command this tool runs is handed to `az` as a list and
    never goes through a shell, so quoting changes nothing about what executes.
    But the printed command is the artifact a phase is approved from, and an
    operator who pastes it is running a different command from the one shown.
    `--location Sweden Central` is two words in a terminal, which `az` reads as
    a stray positional; `--backend-model {resource-id:...,priority:0}` is brace
    expansion, which bash turns into two arguments before `az` sees either.

    `shlex.quote` leaves an ordinary word alone, which is the point -- quoting
    every part would wrap a whole command in single quotes nobody reads past.
    """
    return " ".join(shlex.quote(part) for part in argv)


def render_command(argv: list[str], payloads: dict[str, Any] | None = None, *,
                   indent: str = "") -> list[str]:
    """One rehearsed command, and what each of its `@file` arguments stands for.

    A builder that writes a structured argument to a temporary file leaves the
    command reading `--foundry @<tempfile>`, and everything the step is being
    approved for is in that file: the endpoint, the resource ids, the
    authentication mode. Reviewing the command without it answers nothing --
    a provider endpoint that kept APIM's `/openai` suffix, and would have
    404'd every inference call, sat behind one of these through a whole
    rehearsal and was found by reading this tool's source instead.

    Printed in the order the builder wrote it rather than sorted, because that
    is the file the command would read, and `endpoint` first is also how
    somebody scans it.
    """
    lines = [f"{indent}$ {quoted(argv)}"]
    for flag, payload in (payloads or {}).items():
        # The token as the command shows it, so the block is anchored to the
        # argument it explains rather than to a spelling of it kept here.
        token = argv[argv.index(flag) + 1] if flag in argv else "@<file>"
        lines.append(f"{indent}  {flag} {token} is:")
        body = json.dumps(payload, indent=2, default=str).splitlines()
        lines += [f"{indent}    {line}" for line in body]
    return lines


def render_phases(
    journal: dict[str, Any],
    steps: list[Any],
    *,
    plan: dict[str, Any] | None = None,
    current: str | None = None,
    indent: str = "",
) -> list[str]:
    """The phase checklist: what is done, what is left, where the run is.

    Every `apply` run prints this, not just `--status`, so the list exists in
    the transcript whether or not whoever is driving the tool keeps one. It is
    derived from the journal on each call, so it cannot drift from the run the
    way a hand-kept list does.

    "Done" matches `Executor.phase_complete` -- written-but-unconfirmed counts,
    because `--next-phase` will not return that phase again. Saying `pending`
    for a phase the tool refuses to re-run would point the reader at work they
    cannot do. The unconfirmed part is marked rather than hidden.

    Pass `plan` to count the work this tool has no builder for. Without it a
    phase of nothing but manual items reads as absent from the migration, when
    in fact it is the part nobody will run.
    """
    from .apply import PHASES, STUCK, unperformable_for

    by_hand: dict[str, int] = {}
    for entry in unperformable_for(plan) if plan else []:
        by_hand[entry["phase"]] = by_hand.get(entry["phase"], 0) + 1

    entries = journal.get("steps") or []
    remaining = set(phases_remaining(journal, steps))
    unconfirmed_ids = {e["itemId"] for e in entries if e.get("status") == "unverified"}
    stuck_ids = {e["itemId"] for e in entries if e.get("status") in STUCK}

    lines: list[str] = []
    for name in PHASES:
        planned = [step for step in steps if getattr(step, "phase", None) == name]
        manual = by_hand.get(name, 0)
        mark = "> " if name == current else "  "
        count = f"({len(planned)} steps" + (f", {manual} by hand)" if manual else ")")
        if not planned:
            # A phase with nothing planned is not part of this migration, so it
            # stays off the list -- unless it holds manual work, or is the one
            # being run, where its emptiness is the outcome and "complete" would
            # misread as work done.
            if manual:
                lines.append(f"{indent}{mark}{name:12} {'by hand':10} {count}")
            elif name == current:
                lines.append(f"{indent}{mark}{name:12} {'no steps':10} {count}")
            continue
        ids = {getattr(step, "item_id", None) for step in planned}
        done = name not in remaining
        state = "complete" if done else ("stopped" if ids & stuck_ids else "pending")
        if done and ids & unconfirmed_ids:
            suffix = " (unconfirmed)"
        elif not done and name in (journal.get("rehearsals") or {}):
            suffix = " (rehearsed)"
        else:
            suffix = ""
        lines.append(f"{indent}{mark}{name:12} {state:10} {count}{suffix}")
    return lines


def render_stopped(journal: dict[str, Any], steps: list[Any], phase: str) -> list[str]:
    """What `--phase` can still reach after a phase stopped, and nothing more.

    `Executor.next_phase` returns the first phase that has steps and is not
    complete, and completeness is derived from the journal rather than stored.
    A phase that stopped on a stuck step is never complete, so `--next-phase`
    keeps returning the earliest unfinished phase for as long as its cause
    stands, even if an explicit `--phase` run just stopped in a later phase.
    That is the right answer and has to stay one -- re-running the phase is how
    a fix is confirmed, and passing over a stop would turn a stop into a shrug.
    What was missing is that nothing said so, so the repeat read as the tool
    being out of moves: the lab that found this worked the rest of its run out
    by naming every later phase to `--phase` by hand.

    So this names what is reachable and stops short of advising it. The phases
    are an order, not a list: a later one may name an object this phase was to
    create, and whether it can run before the stop is cleared depends on
    whether that object is there -- a question about the gateway, which nothing
    in the plan answers. Nothing is printed when no later phase has steps,
    because then the repeat is the whole truth.
    """
    from .apply import PHASES

    remaining = phases_remaining(journal, steps)
    later = [name for name in remaining
             if PHASES.index(name) > PHASES.index(phase)]
    if not later:
        return []
    # Wrapped rather than written as fixed lines: which phases are named varies
    # with the plan and with how far the run got, so where the breaks fall
    # cannot be written down. `_wrap` is the one that leaves `--next-phase`
    # whole -- the default breaks it at the hyphen into a flag nobody can type.
    return _wrap(
        f"--next-phase returns {remaining[0]} until it completes; unfinished phases are run "
        f"in order, and a stopped phase is not passed over. --phase can still name phases "
        f"after {phase} that "
        f"have steps: {', '.join(later)}. Each may name an object {phase} was to create, so "
        "whether it can run before this is settled depends on whether that object is already "
        "there.",
        92,
    )


def render_journal(journal: dict[str, Any], steps: list[Any],
                   plan: dict[str, Any] | None = None) -> str:
    """Where the run is: phases done, steps verified, anything stuck."""
    from .apply import STUCK

    lines = ["Migration run"]
    lines.append(f"  target: {journal.get('target')}")
    by_status: dict[str, int] = {}
    for entry in journal.get("steps") or []:
        by_status[entry["status"]] = by_status.get(entry["status"], 0) + 1
    lines.append(f"  steps: {len(steps)} in the plan, "
                 + (", ".join(f"{count} {status}" for status, count in sorted(by_status.items()))
                    or "none executed"))
    lines.extend(render_phases(journal, steps, plan=plan, indent="  "))
    unverified = [e for e in journal.get("steps") or [] if e["status"] == "unverified"]
    if unverified:
        lines.append("  written but not confirmed by this tool:")
        for entry in unverified:
            lines.append(f"    {entry['itemId']} -- {entry.get('detail', '')[:100]}")
    stuck = [e for e in journal.get("steps") or [] if e["status"] in STUCK]
    if stuck:
        lines.append("  stuck:")
        for entry in stuck:
            lines.append(f"    {entry['status']}: {entry['itemId']} -- {entry.get('detail', '')[:120]}")
    if journal.get("acknowledged"):
        lines.append(f"  acknowledged: {', '.join(journal['acknowledged'])}")
    if journal.get("steps") and not phases_remaining(journal, steps):
        lines.append("")
        lines.extend(render_verify(journal, plan))
    return "\n".join(lines)
