from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTRUCTIONS = ROOT / "AGENTS.md"


def test_root_instructions_fit_budget() -> None:
    assert INSTRUCTIONS.is_file() and not INSTRUCTIONS.is_symlink(), (
        "Restore AGENTS.md as a regular file at the repository root."
    )
    with INSTRUCTIONS.open(encoding="utf-8") as source:
        lines = list(source)

    words = sum(len(line.split()) for line in lines)
    assert len(lines) <= 75 and words <= 500, (
        f"Keep AGENTS.md within 75 lines and 500 words (found {len(lines)} lines and {words} words)."
    )


@pytest.mark.parametrize(
    "path", [".github/copilot-instructions.md", ".cursorrules", "CLAUDE.md", "GEMINI.md"]
)
def test_tool_instructions_link_to_root(path: str, tmp_path: Path) -> None:
    link = ROOT / path
    assert link.is_symlink() and link.is_file() and link.resolve() == INSTRUCTIONS, (
        f"Restore {path} as a symbolic link to the root AGENTS.md."
    )

    relocated_instructions = tmp_path / "AGENTS.md"
    relocated_instructions.write_text("original instructions\n", encoding="utf-8")
    relocated_link = tmp_path / path
    relocated_link.parent.mkdir(parents=True, exist_ok=True)
    target = link.readlink()
    assert not target.is_absolute(), f"Keep {path} relative to the repository root."
    relocated_link.symlink_to(target)
    assert relocated_link.is_file() and relocated_link.resolve() == relocated_instructions

    replacement = tmp_path / "AGENTS.md.replacement"
    replacement.write_text("replacement instructions\n", encoding="utf-8")
    replacement.replace(relocated_instructions)
    assert relocated_link.read_text(encoding="utf-8") == "replacement instructions\n"
