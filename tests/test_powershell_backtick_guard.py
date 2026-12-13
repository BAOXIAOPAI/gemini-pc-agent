#!/usr/bin/env python3
"""Isolated regression suite for Windows PowerShell backtick-corruption prevention.

Verifies:
  1. `platform_os.detect_powershell_backtick_risk()` blocks unescaped Markdown inline-code
     spans (`...`) and fenced code blocks (```) inside PowerShell double-quoted strings ("...")
     and expandable here-strings (@"..."@).
  2. Legitimate PowerShell idioms (single-quoted literals '...' / @'...'@, escaped backticks ``,
     escaped quotes `\" / \"\", control escapes `n/`t/`r, literal dollar `$var, line continuation,
     and # / <# ... #> comments) pass without false positives.
  3. `ProcessSupervisor.start_job()` enforces the guard for PowerShell commands before spawning
     processes or creating job logs, while leaving cmd/bash/sh unaffected and executing safe
     single-quoted PowerShell strings with backticks intact.
  4. Agent guidance is present in run_command, start_job, agent_brain, and gemini-web-skill/SKILL.md.
  5. Zero production runtime delta.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent_brain
import platform_os as pos
import process_supervisor as ps
import server as mcp_server
from tests._isolated_harness import (
    isolated_agent_sandbox,
    snapshot_production_state,
    verify_zero_production_delta,
)

FAILS = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global FAILS
    tag = "PASS" if cond else "FAIL"
    print(f"[{tag}] {label}" + (f" ({detail})" if detail else ""))
    if not cond:
        FAILS += 1


def run_unit_checks() -> None:
    print("\n=== [A] High-Confidence Corruption Detection (Must Block) ===")
    risky_cases = [
        (
            "Double-quoted gh pr body with inline code",
            'gh pr create --body "Adds `auth.mode` and `tests/test_oauth21.py`"',
        ),
        (
            "Double-quoted git commit with README/start.ps1 backticks",
            'git commit -m "Update `README.md` and `start.ps1`"',
        ),
        (
            "Double-quoted single-char control-risk backtick (`a`)",
            'Write-Output "Flag `a` triggers bell in PowerShell"',
        ),
        (
            "Double-quoted env var inside backticks (`$PATH`)",
            'Write-Output "Inspect `$PATH` in docs"',
        ),
        (
            "Double-quoted parenthesized inline code (`S256`)",
            'gh issue edit 4 --body "Uses PKCE (`S256`) authentication."',
        ),
        (
            "Double-quoted fenced code block (```)",
            'gh pr edit 5 --body "Example:\n```python\nprint(1)\n```"',
        ),
        (
            "Expandable here-string (@\"...\"@) with inline code",
            '$b = @"\nFixes `oauth_server.py` CSP header.\n"@\nWrite-Output $b',
        ),
        (
            "Expandable here-string (@\"...\"@) with fenced code block",
            '$b = @"\n```json\n{"ok": true}\n```\n"@',
        ),
        (
            "Nested double-quoted string inside $() subexpression",
            'Write-Output "Outer $(Write-Output "Inner `bad` span")"',
        ),
        (
            "Double-quoted inline code right at closing quote (`auth.mode`\")",
            'Write-Output "Corrupts `auth.mode`"',
        ),
        (
            "Double-quoted inline code at closing quote followed by another flag",
            'gh pr create --body "Adds `auth.mode`" --title "Fix quoting"',
        ),
    ]
    for name, cmd in risky_cases:
        risky, reason = pos.detect_powershell_backtick_risk(cmd)
        check(f"A: blocks {name}", risky and "PowerShell" in reason, reason[:70])

    print("\n=== [B] Safe PowerShell Idioms (Zero False Positives) ===")
    safe_cases = [
        ("Plain command without backticks", 'git status --short && echo "hello world"'),
        ("Single-quoted inline code", "gh pr create --body 'Adds `auth.mode` and `README.md`'"),
        ("Single-quoted fenced code block", "Write-Output '```python\nprint(1)\n```'"),
        (
            "Single-quoted literal here-string (@'...'@) with inline + fenced code",
            "$b = @'\nFixes `auth.mode` and `README.md`\n```python\nprint(1)\n```\n'@\nWrite-Output $b",
        ),
        (
            "Single-quoted string with doubled '' quotes and backticks",
            "Write-Output 'It''s `auth.mode` and `new-token.ps1`'",
        ),
        (
            "Double-quoted with properly escaped double backticks (``)",
            'Write-Output "Use ``auth.mode`` and ``README.md`` safely"',
        ),
        (
            "Double-quoted with PowerShell newline/tab escapes (`n, `t, `r)",
            'Write-Output "Line1`nLine2`nLine3`tCol2`r`nEnd"',
        ),
        (
            "Double-quoted with spaced PowerShell escapes (`n `t)",
            'Write-Output " `n `t "',
        ),
        (
            "Double-quoted with escaped quotes (`\" and \"\")",
            'Write-Output "Say `"hello`" and ""world"""',
        ),
        (
            "Double-quoted with PowerShell newline followed by escaped quotes (`n`\"hello`\"\")",
            'Write-Output "Line1 `n`"hello`""',
        ),
        (
            "Double-quoted with escaped dollar signs (`$var)",
            'Write-Output "item=`$foo,`$bar price is `$5 and `$10"',
        ),
        (
            "PowerShell line continuation backtick before newline",
            'Write-Output "hello `\nworld"',
        ),
        (
            "Single-line # comment containing backticks",
            '# Example: `auth.mode` and ```code```\nWrite-Output "clean"',
        ),
        (
            "Block <# ... #> comment containing backticks",
            '<# Uses `README.md` and ```python``` #>\nWrite-Output "clean"',
        ),
        (
            "Subexpression with single-quoted backticks inside double quotes",
            'Write-Output "Result: $(Write-Output \'safe `code` here\')"',
        ),
    ]
    for name, cmd in safe_cases:
        risky, reason = pos.detect_powershell_backtick_risk(cmd)
        check(f"B: allows {name}", not risky, reason)


async def run_supervisor_checks() -> None:
    print("\n=== [C] ProcessSupervisor Integration ===")
    with isolated_agent_sandbox(prefix=".gpa_ps_bt_") as ctx:
        td = ctx["workspace"]
        sup = ctx["supervisor"]
        # 1. PowerShell risky command blocked on Windows (mocked on Linux so both OSes verify)
        with mock.patch.object(pos, "IS_WINDOWS", True):
            blocked = False
            err_msg = ""
            try:
                sup.start_job(
                    'Write-Output "Corrupts `auth.mode`"',
                    shell="powershell",
                    cwd=str(td),
                    check_security=True,
                )
            except ValueError as exc:
                blocked = True
                err_msg = str(exc)
            check(
                "C1: ProcessSupervisor blocks risky PowerShell command before spawning",
                blocked and "Blocked PowerShell command" in err_msg,
                err_msg[:75],
            )
            check(
                "C2: Blocked PowerShell command creates zero job records",
                len(sup.list_jobs()) == 0,
                f"jobs={len(sup.list_jobs())}",
            )

        # 2. Safe single-quoted PowerShell command executes cleanly and preserves literal backticks
        if pos.IS_WINDOWS:
            meta = sup.start_job(
                "Write-Output 'SAFE `auth.mode` `README.md`'",
                shell="powershell",
                cwd=str(td),
                hard_timeout=60,
                check_security=True,
            )
            snap = await sup.wait_job_async(meta["id"], timeout=55.0)
            stdout = (snap or {}).get("stdout", "").strip()
            stderr = (snap or {}).get("stderr", "").strip()
            check(
                "C3: Safe single-quoted PowerShell command executes and preserves literal backticks",
                snap is not None and snap.get("status") == "succeeded" and stdout == "SAFE `auth.mode` `README.md`",
                f"status={snap and snap.get('status')} rc={snap and snap.get('exit_code')} stdout={stdout!r} stderr={stderr!r}",
            )
            # 3. cmd.exe shell is not treated as PowerShell
            meta_cmd = sup.start_job(
                'echo "cmd `ok`"',
                shell="cmd",
                cwd=str(td),
                hard_timeout=15,
                check_security=True,
            )
            snap_cmd = await sup.wait_job_async(meta_cmd["id"], timeout=10.0)
            check(
                "C4: Non-PowerShell cmd shell is not blocked by PowerShell backtick guard",
                snap_cmd is not None and snap_cmd.get("status") == "succeeded",
                f"status={snap_cmd and snap_cmd.get('status')}",
            )
        else:
            meta_sh = sup.start_job(
                'printf "bash_ok\\n"',
                shell="bash",
                cwd=str(td),
                hard_timeout=15,
                check_security=True,
            )
            snap_sh = await sup.wait_job_async(meta_sh["id"], timeout=10.0)
            check(
                "C3/C4: POSIX bash execution unaffected by PowerShell guard",
                snap_sh is not None and snap_sh.get("status") == "succeeded",
                f"status={snap_sh and snap_sh.get('status')}",
            )
        sup.shutdown()
        await asyncio.sleep(0.15)


def run_guidance_checks() -> None:
    print("\n=== [D] Proactive Agent Guidance Parity ===")
    run_cmd_doc = mcp_server.run_command.__doc__ or ""
    check(
        "D1: run_command docstring documents PowerShell backtick safety",
        "backtick" in run_cmd_doc.lower() and "--body-file" in run_cmd_doc,
    )
    jobs_src = (ROOT / "tools" / "jobs.py").read_text(encoding="utf-8")
    check(
        "D2: start_job docstring documents PowerShell backtick safety",
        "backticks" in jobs_src.lower() and "--body-file" in jobs_src,
    )
    coding_rules = agent_brain.PERSONA_PRESETS["coding"]["rules"]
    check(
        "D3: agent_brain coding preset includes Windows PowerShell quoting principle",
        "Windows PowerShell quoting" in coding_rules and "--body-file" in coding_rules,
    )
    skill_md = (ROOT / "gemini-web-skill" / "SKILL.md").read_text(encoding="utf-8")
    check(
        "D4: gemini-web-skill/SKILL.md documents Windows PowerShell quoting safety",
        "Windows PowerShell quoting safety" in skill_md and "--body-file" in skill_md,
    )


def main() -> int:
    before = snapshot_production_state(ROOT)
    run_unit_checks()
    asyncio.run(run_supervisor_checks())
    run_guidance_checks()

    ok_delta, diffs = verify_zero_production_delta(ROOT, before)
    check("E1: Zero production runtime delta", ok_delta, f"diffs={diffs}")

    print(f"\n=== PowerShell Backtick Guard Results: FAILS={FAILS} ===")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
