# Repository Instructions

**Done requires green gates.** Before any `git commit` or completion claim, you MUST run every command in Local Gate and report the results. A failing or skipped gate means the task is NOT complete.

RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` = MUST NOT; `AVOID` = SHOULD NOT.

## Local Gate

Run from the repo root. E2E uses isolated display `:97` plus temporary state/cache and MUST NOT touch active `:99` sessions.

```bash
uvx ruff check cu_pkg tests scripts
uvx --with pyyaml python -c 'import pathlib,yaml; t=pathlib.Path("skills/computer-use/SKILL.md").read_text(encoding="utf-8"); _,fm,_=t.split("---\n",2); d=yaml.safe_load(fm); assert d.get("name")=="computer-use" and isinstance(d.get("description"),str) and d["description"]'
python3 -m unittest tests/test_unit.py -v
python3 tests/test_e2e.py
python3 scripts/bench.py --runs 2 --json > /dev/null
```

- Before final handoff, you MUST run the full commands above; `-k` filters are for debugging only.
- Local E2E MUST show 0 failures and 0 skips for CI-required toolkits. When Chromium, mousepad, zenity, and PyQt6 are installed, also run `CI=1 python3 tests/test_e2e.py` to enforce the same hard assertions as CI; otherwise explicitly report which toolkit was skipped or fell back.
- If you changed `tests/` or E2E behavior, rerun the full E2E suite. NEVER weaken assertions or skip CI-required toolkits to make it pass.
- When CI is available, check the latest run with read-only `gh run list` / `gh run view` and report failures.

## Change Rules

- Fix the root cause; add or update a regression test for behavior changes and bug fixes.
- CLI/API behavior changes MUST update `cu_pkg/api.py`, `skills/computer-use/SKILL.md`, `README.md`, and `CHANGELOG.md` in the same commit.
- Version bumps MUST update `pyproject.toml`, `cu_pkg/__init__.py`, and `CHANGELOG.md` together (unit tests enforce the first two match).
- `skills/computer-use/SKILL.md` YAML frontmatter MUST stay valid; quote `description` when it contains `: `.
- Skill data ships via `tool.setuptools.data-files`; `cu-headless skill-path` MUST resolve it in both source checkout and installed wheel. Before tagging a release, build and install the wheel in a temporary environment, run `cu-headless --version` and `cu-headless skill-path`, then remove build artifacts.
- NEVER leave build artifacts (`build/`, `dist/`, `*.egg-info/`, temp Xvfb sockets) in the work tree.
- Pushing, tagging, and GitHub Release writes remain manual user actions; do not run them without explicit user instruction.

**Final check: NEVER claim completion or commit while any Local Gate command fails.**
