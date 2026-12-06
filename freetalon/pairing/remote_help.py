"""Off-node guided help: symptoms no working screen can show.

Backlog #100 (Pat, 2026-12-05): a fleet node's own GUIDED HELP menu
once offered "Screen is blank" and "Node will not turn on" -- states
in which that menu itself cannot be seen, so the people who had the
problem could never reach the help for it. Those two flows therefore
do NOT live in node_console.py's FLOWS (the node's own menu keeps
only symptoms a person standing at a WORKING screen can have).

They live here, on the control side, and the pairing server serves
them under /fleet/help (see CONTRACT.md, "Fleet update channel") so
a person at a SURVIVING node's screen, or at the control screen, can
open the steps and walk over to the dark node with them in hand.
The flow bodies are the ones that used to sit in the console menu,
moved unchanged -- same plain language, same steps, same outcome
codes (SCR-*, PWR-*) to read out to the control side.

Control-side only: this module is never shipped to a node. The node
console is a single standalone stdlib file by design (DESIGN.md),
so nothing here may be imported by node_console.py.
"""

from __future__ import annotations

# Same state-machine shape as node_console.FLOWS: a step says
# something, asks a yes/no question, and branches by step id; an
# outcome ends the flow with a code to read out to the control side.
REMOTE_FLOWS = {
    "screen-blank": {
        "title": "Screen is blank",
        "start": "s1",
        "steps": {
            "s1": {
                "say": ["Look at the monitor (the screen itself)."],
                "ask": "Is the monitor's power light ON?",
                "yes": "s2",
                "no": "s3",
            },
            "s2": {
                "say": [
                    "The screen may just be asleep. Press any key on",
                    "the keyboard once — the SPACE bar is a good one —",
                    "and wait 5 seconds.",
                ],
                "ask": "Did the picture come back?",
                "yes": "fixed_screen",
                "no": "s4",
            },
            "s3": {
                "say": [
                    "Check the monitor's power cable at both ends and",
                    "press its power button once.",
                ],
                "ask": "Did the power light come ON?",
                "yes": "s2",
                "no": "bad_screen",
            },
            "s4": {
                "say": [
                    "Check the picture cable between the node and the",
                    "monitor. Push it in firmly at BOTH ends.",
                ],
                "ask": "Did the picture come back?",
                "yes": "fixed_screen",
                "no": "bad_screen",
            },
        },
        "outcomes": {
            "fixed_screen": ("SCR-FIXED", "Fixed — the screen is back. "
                                          "Nothing else to do."),
            "bad_screen": ("SCR-3", "The monitor has power but no picture, and "
                                    "the cable is seated. Tell the control "
                                    "screen: SCR-3"),
        },
    },
    "wont-turn-on": {
        "title": "Node will not turn on",
        "start": "s1",
        "steps": {
            "s1": {
                "say": [
                    "Check the power cable: pushed in firmly at the",
                    "back of the node, and plugged in at the wall or",
                    "power strip.",
                ],
                "ask": "Is the cable firmly in at both ends?",
                "yes": "s2",
                "no": "s2_fix",
            },
            "s2_fix": {
                "say": ["Push it in firmly at both ends now."],
                "ask": "Done?",
                "yes": "s2",
                "no": "s2",
            },
            "s2": {
                "say": [
                    "Look at the power strip or outlet: is the strip",
                    "switched ON? Try something you know works — a",
                    "phone charger — in the same outlet.",
                ],
                "ask": "Does the outlet have power?",
                "yes": "s3",
                "no": "bad_power",
            },
            "s3": {
                "say": [
                    "On the back of the node, near the power cable,",
                    "there may be a small rocker switch. It should",
                    "be at | (on), not O (off). Set it to |, then",
                    "press the power button on the front.",
                ],
                "ask": "Did the node start up (fans, lights)?",
                "yes": "fixed_power",
                "no": "bad_power2",
            },
        },
        "outcomes": {
            "fixed_power": ("PWR-FIXED", "Fixed — the node is starting. Wait "
                                         "for this console to appear."),
            "bad_power": ("PWR-2", "No power at the outlet or strip. Tell the "
                                   "control screen: PWR-2"),
            "bad_power2": ("PWR-3", "Power is reaching the node but it will not "
                                    "start. Tell the control screen: PWR-3 — "
                                    "do not open the case."),
        },
    },
}


def remote_help_index() -> dict:
    """The /fleet/help index payload: every off-node flow, by slug."""
    return {
        "flows": [
            {
                "slug": slug,
                "title": flow["title"],
                "url": "/fleet/help/%s" % slug,
            }
            for slug, flow in sorted(REMOTE_FLOWS.items())
        ]
    }


def remote_flow_payload(slug: str) -> dict | None:
    """One off-node flow as a JSON-ready dict, or None for no such slug.

    Steps and outcomes keep the console's state-machine shape so a
    helper screen can walk the flow interactively exactly like the
    node's own run_flow does, asking the person standing at the dark
    node what they see.
    """
    flow = REMOTE_FLOWS.get(slug)
    if flow is None:
        return None
    return {
        "slug": slug,
        "title": flow["title"],
        "start": flow["start"],
        "steps": flow["steps"],
        "outcomes": {
            key: {"code": code, "text": text}
            for key, (code, text) in flow["outcomes"].items()
        },
    }


def render_flow_lines(slug: str) -> list[str] | None:
    """One off-node flow as plain-text lines, or None for no such slug.

    For a helper screen with no flow walker: every step in full, with
    its question and where each answer leads, then every outcome with
    its code. Read top to bottom at the dark node.
    """
    flow = REMOTE_FLOWS.get(slug)
    if flow is None:
        return None
    lines = [flow["title"].upper(), "=" * 44, ""]
    for step_id in sorted(flow["steps"]):
        step = flow["steps"][step_id]
        lines += list(step["say"])
        lines.append("Ask: %s" % step["ask"])
        lines.append("  Yes -> %s   No -> %s" % (step["yes"], step["no"]))
        lines.append("")
    lines.append("OUTCOMES")
    for key in sorted(flow["outcomes"]):
        code, text = flow["outcomes"][key]
        lines.append("%s (%s): %s" % (code, key, text))
    return lines
