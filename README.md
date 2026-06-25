# openapi-ai-readiness-auditor

Measure how consumable an OpenAPI spec is for LLM agents, then improve it.

An agent does not read your API the way a human does. It selects a tool by its
`operationId`. It ranks candidates by their `summary`. It infers each argument
from the parameter `description`. It predicts the response shape from the
response `schema`. Every piece of metadata you leave out is a piece the agent
guesses. Guessed calls are hallucinated calls: wrong tool, wrong arguments,
mishandled results.

This repo scores that risk. It runs a 15-rule [Spectral](https://github.com/stoplightio/spectral)
ruleset over a spec, weights the findings by severity, normalises by spec size,
and prints a single 0–100 number. The score is deterministic: same spec plus
same ruleset gives the same number on every run.

## The numbers

The repo ships two synthetic specs for a fictional bookstore API. They are the
same API. The second is the first with every finding fixed.

| Spec | Score | Findings (error / warn / info) |
| --- | --- | --- |
| `examples/sample-api.yaml` | **43 / 100** | 4 / 11 / 3 |
| `examples/sample-api-improved.yaml` | **100 / 100** | 0 / 0 / 0 |

These are measured, not illustrative. They are the live output of `score.py`
against the two checked-in specs. Reproduce them below.

## Reproduce from scratch

Two commands. The first installs both engines, the second prints the headline
number.

```bash
npm install @stoplight/spectral-cli && pip install -r requirements.txt
python scripts/score.py examples/sample-api.yaml
```

Then run the improved spec to see the delta:

```bash
python scripts/score.py examples/sample-api-improved.yaml
```

## How the score works

1. **Lint.** Spectral runs `rulesets/ai-readiness.yaml` against the spec and
   emits structured findings. Each finding carries a rule code and a severity.
2. **Weight.** Each finding is weighted by severity: `error = 3`, `warn = 2`,
   `info = 1`. Errors break tool selection or argument/return inference. Warnings
   force the agent to guess. Info findings remove useful grounding. Summing gives
   a raw weighted penalty.
3. **Normalise by surface area.** Count the spec's *scoreable surfaces*:
   operations + parameters + schema properties. These are the exact things an
   agent reads to choose a tool, build arguments, and interpret a response. The
   penalty capacity is `surfaces × 2.5`.
4. **Score.** `score = 100 × (1 − min(1, penalty ÷ capacity))`, rounded to an
   integer. Zero findings is 100. Penalty at or above capacity is 0.

Why normalise by surface area: a 200-operation spec accumulates more raw
findings than a 5-operation spec even when it is better documented per endpoint.
Unnormalised, the score would just track spec size. Dividing by surface count
measures documentation *density* — quality per thing an agent reads — which is
what predicts agent behaviour, and it makes scores comparable across specs of
different sizes.

## Limitations

This is a measurement tool, and the measurement is narrow. Be honest about it.

1. **It measures completeness, not correctness.** A `description` that is present
   but wrong scores the same as a perfect one. The tool cannot tell a true
   `summary` from a misleading one.
2. **The weights and the surface budget are judgement calls.** `error=3, warn=2,
   info=1` and the `× 2.5` capacity are defensible, not derived. They are
   constants at the top of `score.py`; retune them for your own bar, but a score
   is only comparable against others using the same constants.
3. **Surface counting is approximate.** It counts operations, parameters, and
   schema properties (recursing into nested schemas). It does not account for
   `$ref` reuse or weight large schemas against small ones.
4. **It does not run the API or the agent.** A high score predicts an agent *can*
   read the spec. It is a leading indicator, not an end-to-end eval.

## Repo layout

```
rulesets/ai-readiness.yaml         15 Spectral rules, one per agent failure mode
scripts/score.py                   runs Spectral, weights, normalises, scores
examples/sample-api.yaml           synthetic mixed-quality spec  (scores 43)
examples/sample-api-improved.yaml  same spec, findings fixed     (scores 100)
.github/workflows/ai-readiness.yml CI gate using --fail-under
```

## CLI

```
python scripts/score.py SPEC [--ruleset PATH] [--spectral PATH]
                              [--json] [--fail-under N]
```

`--json` emits a machine-readable result. `--fail-under N` exits 1 when the score
is below `N`, which is how the CI workflow gates merges.

## The 15 rules

Each rule maps to one concrete way an under-documented spec degrades an agent.

| Rule | Severity | Agent failure mode |
| --- | --- | --- |
| `ai-operation-operationid` | error | No stable handle to invoke the tool |
| `ai-operationid-valid-identifier` | warn | operationId unusable as a function name |
| `ai-operation-summary` | error | Tool not chosen during selection |
| `ai-operation-description` | warn | No context to reason about the call |
| `ai-operation-tags` | info | Tool hard to surface in large menus |
| `ai-parameter-description` | error | Argument meaning hallucinated |
| `ai-parameter-typed` | error | Argument serialised with wrong type |
| `ai-parameter-value-grounding` | info | Legal values invented |
| `ai-request-body-description` | warn | Payload assembled by guesswork |
| `ai-request-body-schema` | error | Structurally invalid body emitted |
| `ai-success-response-present` | error | Cannot tell what success returns |
| `ai-response-description` | warn | Returned data misread |
| `ai-response-schema` | error | Output shape unknown; chaining breaks |
| `ai-error-responses-documented` | warn | Failed calls cannot be repaired |
| `ai-schema-property-description` | warn | Fields silently misinterpreted |

