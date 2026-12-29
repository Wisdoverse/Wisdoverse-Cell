"""Check the historical repair map in source archives or against a full Git history."""

import ast
import csv
import re
import subprocess
import sys
from collections import Counter
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAP = Path("docs/evidence/historical-fixes.tsv")
HEADER = ["revision", "behavior", "evidence", "reference", "boundary", "gap"]
FIX = re.compile(r"(?:fix|bugfix)[(:!]", re.IGNORECASE)
SHA = re.compile("[0-9a-f]{40}")


@cache
def _selectors(path: Path) -> Counter[str]:
    source = path.read_text(encoding="utf-8")
    if path.suffix == ".py":
        names: Counter[str] = Counter()
        for node in ast.parse(source, filename=str(path)).body:
            owner = isinstance(node, ast.ClassDef)
            for item in node.body if owner else [node]:
                if isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and item.name.startswith("test_"):
                    names[f"{node.name}::{item.name}" if owner else item.name] += 1
        return names
    if path.suffix in {".ts", ".tsx"}:
        # Parameterized tests keep the title template in source.
        titles = re.findall(r"""(?:\b(?:it|test)|\))\(\s*(["'`])([^\n]*?)\1\s*,""", source)
        return Counter(title for _, title in titles)
    if path.suffix == ".rs":
        return Counter(
            re.findall(r"(?m)^\s*#\[(?:tokio::)?test\]\s*(?:async\s+)?fn\s+(\w+)\(", source)
        )
    if path.suffix == ".lean":
        return Counter(re.findall(r"(?m)^theorem\s+([\w'.]+)", source))
    return Counter()


def _read_map(root: Path, tracked: set[str] | None = None) -> dict[tuple[str, str], str]:
    seen: dict[tuple[str, str], str] = {}
    with (root / MAP).open(encoding="utf-8", newline="") as stream:
        rows = csv.reader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
        if next(rows, []) != HEADER:
            raise ValueError(f"{MAP} requires {HEADER}")
        for line, row in enumerate(rows, 2):
            location = f"{MAP}:{line}"
            if len(row) != len(HEADER) or not all(field.strip() for field in row):
                raise ValueError(f"{location} requires six nonempty fields")
            revision, behavior, evidence, reference, _, _ = row
            if not SHA.fullmatch(revision) or (revision, behavior) in seen:
                raise ValueError(f"{location} requires a full revision and a distinct behavior")
            seen[revision, behavior] = evidence
            source, separator, selector = reference.partition("::")
            path = (root / source).resolve()
            if (
                not path.is_relative_to(root)
                or path.relative_to(root).as_posix() != source
                or not path.is_file()
                or (tracked is not None and source not in tracked)
            ):
                raise ValueError(f"{location} has an invalid source path {source!r}")
            if evidence in {"static", "retired"}:
                if separator:
                    raise ValueError(f"{location} requires only a source path")
            elif (
                evidence not in {"example", "enumeration", "schedule", "proof"}
                or (evidence == "proof") != (path.suffix == ".lean")
                or _selectors(path)[selector] != 1
            ):
                raise ValueError(
                    f"{location} has invalid or ambiguous {evidence} evidence {reference!r}"
                )
    if not seen:
        raise ValueError(f"{MAP} is empty")
    return seen


def test_historical_evidence_references() -> None:
    _read_map(ROOT)


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) != 2 or not SHA.fullmatch(sys.argv[1]):
        raise SystemExit(f"Usage: python {sys.argv[0]} <full pinned Git revision>")
    pin = sys.argv[1]
    if _git("rev-parse", "--is-shallow-repository").strip() != "false":
        raise SystemExit("Use a full clone for the public history inventory")
    if _git("rev-parse", "--verify", f"{pin}^{{commit}}").strip() != pin:
        raise SystemExit("The pinned revision must identify a commit")
    rows = _read_map(ROOT, set(_git("ls-files", "-z").split("\0")))
    mapped = {revision for revision, _ in rows}
    log = _git("log", "--no-merges", "--format=%H %s", pin)
    history = dict(line.split(" ", 1) for line in log.split("\n") if line)
    fixes = {revision for revision, subject in history.items() if FIX.match(subject)}
    if unknown := mapped - history.keys():
        raise SystemExit(f"Revisions outside pinned non-merge history: {sorted(unknown)}")
    if missing := fixes - mapped:
        raise SystemExit(f"Unmapped conventional fixes: {sorted(missing)}")
    print(f"{len(fixes)} conventional fixes, {len(mapped - fixes)} supplemental revisions")
    print(f"{len(history)} non-merge commits, {len(mapped)} mapped revisions, {len(rows)} rows")
    counts = Counter(rows.values())
    print("Evidence rows", ", ".join(f"{kind}={count}" for kind, count in sorted(counts.items())))
    with_checks = {
        revision for (revision, _), kind in rows.items() if kind in {"enumeration", "schedule", "proof"}
    }
    print(
        f"{len(with_checks)} mapped revisions with an enumeration, schedule or proof, "
        f"{len(mapped - with_checks)} without"
    )
