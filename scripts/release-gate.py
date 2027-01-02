#!/usr/bin/env python3
"""Does this run have anything to publish? Used by both release workflows.

release-gate.py <prior.json> <current.json> compares the pair inventory of the last
release with this run's (scripts/pair-inventory.py) and writes changed=true|false to
GITHUB_OUTPUT: true when a pair was added, removed or has another sha256, or when
FORCE_PUBLISH is "true" (an app-code-only release). The source and deploy jobs both
run it, so a version is listed on the source page only when it is also published.
"""
import json
import os
import sys

prior, current = ({e["pair"]: e for e in json.load(open(p))} for p in sys.argv[1:3])
added = sorted(set(current) - set(prior))
removed = sorted(set(prior) - set(current))
changed = sorted(p for p in current if p in prior
                 and prior[p].get("sha256") != current[p].get("sha256"))
forced = os.environ.get("FORCE_PUBLISH") == "true"
any_change = bool(added or removed or changed) or forced
print(f"added={len(added)} removed={len(removed)} changed={len(changed)} forced={forced}")
for p in changed:
    print(f"  {p}: {prior[p].get('version') or '?'} -> {current[p].get('version') or '?'}")
if out := os.environ.get("GITHUB_OUTPUT"):
    with open(out, "a") as f:
        f.write(f"changed={'true' if any_change else 'false'}\n")
