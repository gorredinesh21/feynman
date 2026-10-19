#!/usr/bin/env python3
"""
FEYNMAN playbooks — pre-written master prompts for recurring tasks.

A playbook is a markdown file in FEYNMAN_DATA/playbooks/:

    ---
    name: flipkart-order
    description: one line — what this playbook is for
    triggers: order from flipkart, buy on flipkart
    variables:
      - ITEM: the product to order (required)
      - QTY: how many (default: 1)
    ---
    # TASK: ...
    (body with {{ITEM}} / {{QTY}} slots)

Accuracy contract baked into every render (appended automatically):
workers get GOAL → STEPS → RULES → REPORT structure and an explicit
"never guess missing information" clause — the lessons from real runs.
"""
import os
import re

try:
    from . import config
except ImportError:
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from feynman import config

PLAYBOOK_DIR = os.path.join(config.DATA_DIR, "playbooks")
os.makedirs(PLAYBOOK_DIR, exist_ok=True)

FM = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.S)
VAR_LINE = re.compile(r"-\s*([A-Z_][A-Z0-9_]*):\s*(.+)")

ACCURACY_CONTRACT = """

## ACCURACY CONTRACT (always applies)
- Follow the steps in order. If a step cannot be done, STOP and report
  exactly which step failed and why — never skip silently, never improvise
  a different plan.
- If any information you need is missing or ambiguous, STOP and report what
  is missing. NEVER guess, never fabricate details (names, ids, prices).
- When you finish or block, end with the REPORT section filled in.
"""


def _parse(path):
    raw = open(path, encoding="utf-8", errors="replace").read()
    m = FM.match(raw)
    if not m:
        return None
    meta_txt, body = m.groups()
    meta = {"name": os.path.basename(path)[:-3], "description": "",
            "triggers": "", "variables": []}
    for line in meta_txt.splitlines():
        if line.startswith("name:"):
            meta["name"] = line.split(":", 1)[1].strip()
        elif line.startswith("description:"):
            meta["description"] = line.split(":", 1)[1].strip()
        elif line.startswith("triggers:"):
            meta["triggers"] = line.split(":", 1)[1].strip()
        elif line.lstrip().startswith("- ") and ":" in line:
            vm = VAR_LINE.match(line.strip())
            if vm:
                meta["variables"].append({"name": vm.group(1), "desc": vm.group(2).strip()})
    return {"meta": meta, "body": body.strip()}


def load_all():
    out = {}
    for f in sorted(os.listdir(PLAYBOOK_DIR)):
        if f.endswith(".md"):
            p = _parse(os.path.join(PLAYBOOK_DIR, f))
            if p:
                out[p["meta"]["name"]] = p
    return out


def index_block():
    """Compact index for the system prompt — how Feynman knows what exists."""
    pbs = load_all()
    if not pbs:
        return ("PLAYBOOKS: none learned yet. For any recurring task, compose "
                "a full master prompt per MANAGER CRAFT. If Dinesh asks to "
                "make a process repeatable, offer to teach it as a playbook "
                "(playbook_manage).")
    lines = ["PLAYBOOKS (reusable task templates — ALWAYS prefer these over "
             "composing from scratch; call playbook_view to load one, fill "
             "its {{VARIABLES}} from Dinesh's words, then fire_task):"]
    for p in pbs.values():
        m = p["meta"]
        vars_ = ", ".join(v["name"] for v in m["variables"]) or "-"
        lines.append(f"- {m['name']}: {m['description']} | vars: {vars_} | "
                     f"triggers: {m['triggers']}")
    return "\n".join(lines)


def render(name, variables=None):
    """Fill {{SLOTS}} and return the final worker-ready master prompt."""
    pbs = load_all()
    p = pbs.get(name)
    if not p:
        return f"ERROR: no playbook named '{name}'. Available: {list(pbs)}"
    variables = variables or {}
    body = p["body"]
    # defaults from the variable spec, e.g. "(default: 1)"
    for v in p["meta"]["variables"]:
        dm = re.search(r"\(default:\s*([^)]+)\)", v["desc"], re.I)
        if v["name"] not in variables and dm:
            variables[v["name"]] = dm.group(1).strip()
    missing = [v["name"] for v in p["meta"]["variables"]
               if "required" in v["desc"].lower() and v["name"] not in variables]
    if missing:
        return f"ERROR: missing required variables: {missing}. Ask Dinesh, " \
               f"then render again."
    def sub(match):
        return str(variables.get(match.group(1), match.group(0)))
    return re.sub(r"\{\{([A-Z0-9_]+)\}\}", sub, body) + ACCURACY_CONTRACT


def save(name, content):
    safe = re.sub(r"[^a-z0-9-]", "", name.lower())
    path = os.path.join(PLAYBOOK_DIR, f"{safe}.md")
    open(path, "w", encoding="utf-8").write(content)
    return path


def delete(name):
    safe = re.sub(r"[^a-z0-9-]", "", name.lower())
    path = os.path.join(PLAYBOOK_DIR, f"{safe}.md")
    if os.path.exists(path):
        os.remove(path)
        return True
    return False
