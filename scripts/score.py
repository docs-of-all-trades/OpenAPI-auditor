#!/usr/bin/env python3
"""
score.py - AI-readiness scorer for OpenAPI specs.

Runs the Spectral ruleset in rulesets/ai-readiness.yaml against an OpenAPI spec,
parses the findings, weights them by severity, normalises by the number of
"scoreable surfaces" in the spec (operations + parameters + schema properties),
and emits a 0-100 score.

The score is DETERMINISTIC: the same spec linted with the same ruleset produces
the same number on every run. Nothing here depends on time, ordering, network
state or randomness.

Usage:
    python scripts/score.py SPEC [options]

Options:
    --ruleset PATH     Spectral ruleset to use
                       (default: rulesets/ai-readiness.yaml relative to repo root)
    --spectral PATH    Path to the spectral binary (default: auto-detect)
    --json             Emit machine-readable JSON instead of a text report
    --fail-under N     Exit 1 if the score is below N (CI gate). Default: no gate.

Exit codes:
    0  success (and, if --fail-under given, score >= N)
    1  score below --fail-under threshold
    2  usage / execution error (spectral missing, spec unreadable, etc.)
"""

import argparse
import json
import os
import shutil
import subprocess
import sys

# --- Scoring constants -------------------------------------------------------

# Weight applied to each finding by its severity. These are a deliberate
# judgement call and are documented as such in the README:
#   error -> breaks tool selection / argument / return inference
#   warn  -> forces the agent to guess; raises hallucination risk
#   info  -> removes a useful grounding signal
SEVERITY_WEIGHT = {
    0: 3,  # spectral "error"
    1: 2,  # spectral "warn"
    2: 1,  # spectral "info"
    3: 0,  # spectral "hint" (unused by this ruleset; counted as 0)
}

SEVERITY_NAME = {0: "error", 1: "warn", 2: "info", 3: "hint"}

# Penalty budget per scoreable surface. The score reaches 0 when the weighted
# penalty equals (surfaces * SURFACE_PENALTY_BUDGET). Larger values are more
# forgiving. This is the single knob that sets the scale of the score and is
# documented in the README.
SURFACE_PENALTY_BUDGET = 2.5

HTTP_METHODS = {"get", "put", "post", "delete", "patch", "options", "head", "trace"}


# --- Spec surface counting ---------------------------------------------------

def _load_spec(path):
    try:
        import yaml  # PyYAML
    except ImportError:
        sys.stderr.write(
            "error: PyYAML is required. Install with: pip install -r requirements.txt\n"
        )
        sys.exit(2)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except OSError as exc:
        sys.stderr.write(f"error: cannot read spec {path!r}: {exc}\n")
        sys.exit(2)


def _count_properties(schema):
    """Recursively count declared properties inside a schema object."""
    if not isinstance(schema, dict):
        return 0
    total = 0
    props = schema.get("properties")
    if isinstance(props, dict):
        total += len(props)
        for sub in props.values():
            total += _count_properties(sub)
    # array item schemas can declare properties too
    items = schema.get("items")
    if isinstance(items, dict):
        total += _count_properties(items)
    return total


def count_surfaces(spec):
    """
    Count scoreable surfaces: operations + parameters + schema properties.

    These are the parts of a spec an agent actually reads to choose a tool,
    build its arguments and interpret the response. Normalising by this count
    keeps the score comparable across specs of different sizes.
    """
    operations = 0
    parameters = 0
    properties = 0

    paths = (spec or {}).get("paths", {}) or {}
    for path_item in paths.values():
        if not isinstance(path_item, dict):
            continue
        # path-level parameters
        for _ in path_item.get("parameters", []) or []:
            parameters += 1
        for method, op in path_item.items():
            if method.lower() not in HTTP_METHODS:
                continue
            if not isinstance(op, dict):
                continue
            operations += 1
            for _ in op.get("parameters", []) or []:
                parameters += 1

    schemas = ((spec or {}).get("components", {}) or {}).get("schemas", {}) or {}
    for schema in schemas.values():
        properties += _count_properties(schema)

    return {
        "operations": operations,
        "parameters": parameters,
        "properties": properties,
        "total": operations + parameters + properties,
    }


# --- Spectral invocation -----------------------------------------------------

def _find_spectral(explicit):
    if explicit:
        return explicit
    # local install first, then PATH
    here = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(here)
    for candidate in (
        os.path.join(repo_root, ".toolcache", "node_modules", ".bin", "spectral"),
        os.path.join(repo_root, "node_modules", ".bin", "spectral"),
    ):
        if os.path.isfile(candidate):
            return candidate
    found = shutil.which("spectral")
    if found:
        return found
    return None


def run_spectral(spec_path, ruleset_path, spectral_bin):
    cmd = [
        spectral_bin,
        "lint",
        spec_path,
        "--ruleset",
        ruleset_path,
        "--format",
        "json",
        "--quiet",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        sys.stderr.write(f"error: spectral binary not found at {spectral_bin!r}\n")
        sys.exit(2)
    # Spectral exits non-zero when it emits error-severity findings. That is the
    # normal, expected case here, so we do not treat a non-zero exit as failure.
    # We only fail if we cannot parse JSON output.
    out = proc.stdout.strip()
    if not out:
        # No findings at all -> spectral prints "No results" to stderr and an
        # empty/absent JSON body. Treat as zero findings.
        if proc.returncode not in (0, 1):
            sys.stderr.write(proc.stderr)
            sys.stderr.write(f"error: spectral exited {proc.returncode}\n")
            sys.exit(2)
        return []
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        sys.stderr.write("error: could not parse spectral JSON output\n")
        sys.exit(2)


# --- Scoring -----------------------------------------------------------------

def score(findings, surfaces):
    by_severity = {0: 0, 1: 0, 2: 0, 3: 0}
    by_rule = {}
    penalty = 0
    for f in findings:
        sev = f.get("severity", 0)
        by_severity[sev] = by_severity.get(sev, 0) + 1
        weight = SEVERITY_WEIGHT.get(sev, 0)
        penalty += weight
        code = f.get("code", "<unknown>")
        by_rule[code] = by_rule.get(code, 0) + 1

    total_surfaces = max(surfaces["total"], 1)
    capacity = total_surfaces * SURFACE_PENALTY_BUDGET
    raw = penalty / capacity if capacity else 0.0
    value = round(100 * (1 - min(1.0, raw)))

    return {
        "score": value,
        "weighted_penalty": penalty,
        "surfaces": surfaces,
        "penalty_capacity": round(capacity, 2),
        "findings_total": len(findings),
        "findings_by_severity": {
            SEVERITY_NAME[s]: by_severity.get(s, 0) for s in (0, 1, 2, 3)
        },
        "findings_by_rule": dict(sorted(by_rule.items())),
    }


# --- Reporting ---------------------------------------------------------------

def render_report(result, spec_path):
    s = result["surfaces"]
    lines = []
    lines.append("OpenAPI AI-Readiness Report")
    lines.append("=" * 40)
    lines.append(f"Spec: {spec_path}")
    lines.append("")
    lines.append(f"SCORE: {result['score']}/100")
    lines.append("")
    lines.append("Scoreable surfaces")
    lines.append(f"  operations         {s['operations']}")
    lines.append(f"  parameters         {s['parameters']}")
    lines.append(f"  schema properties  {s['properties']}")
    lines.append(f"  total              {s['total']}")
    lines.append("")
    lines.append("Findings")
    sev = result["findings_by_severity"]
    lines.append(f"  error  {sev['error']}  (weight 3 each)")
    lines.append(f"  warn   {sev['warn']}  (weight 2 each)")
    lines.append(f"  info   {sev['info']}  (weight 1 each)")
    lines.append(f"  total  {result['findings_total']}")
    lines.append(f"  weighted penalty   {result['weighted_penalty']}")
    lines.append(f"  penalty capacity   {result['penalty_capacity']}"
                 f"  (surfaces * {SURFACE_PENALTY_BUDGET})")
    lines.append("")
    if result["findings_by_rule"]:
        lines.append("Findings by rule")
        for code, n in result["findings_by_rule"].items():
            lines.append(f"  {n:>3}  {code}")
    else:
        lines.append("No findings. Spec is fully consumable under this ruleset.")
    return "\n".join(lines)


# --- CLI ---------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Score how consumable an OpenAPI spec is for LLM agents."
    )
    parser.add_argument("spec", help="path to the OpenAPI spec (YAML or JSON)")
    here = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(here)
    parser.add_argument(
        "--ruleset",
        default=os.path.join(repo_root, "rulesets", "ai-readiness.yaml"),
        help="Spectral ruleset path",
    )
    parser.add_argument("--spectral", default=None, help="path to spectral binary")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument(
        "--fail-under",
        type=float,
        default=None,
        metavar="N",
        help="exit 1 if score < N (CI gate)",
    )
    args = parser.parse_args(argv)

    if not os.path.isfile(args.spec):
        sys.stderr.write(f"error: spec not found: {args.spec}\n")
        return 2
    if not os.path.isfile(args.ruleset):
        sys.stderr.write(f"error: ruleset not found: {args.ruleset}\n")
        return 2

    spectral_bin = _find_spectral(args.spectral)
    if not spectral_bin:
        sys.stderr.write(
            "error: spectral not found. Install it with:\n"
            "  npm install @stoplight/spectral-cli\n"
            "or pass --spectral /path/to/spectral\n"
        )
        return 2

    spec = _load_spec(args.spec)
    surfaces = count_surfaces(spec)
    findings = run_spectral(args.spec, args.ruleset, spectral_bin)
    result = score(findings, surfaces)

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(render_report(result, args.spec))

    if args.fail_under is not None and result["score"] < args.fail_under:
        sys.stderr.write(
            f"\nFAIL: score {result['score']} is below threshold {args.fail_under}\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
