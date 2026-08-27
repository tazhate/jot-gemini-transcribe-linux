# Design specs

These documents come from the upstream macOS project and describe it: they name
Swift types, AppKit APIs and macOS behaviours that no longer exist in this fork.

They are kept because the reasoning in them still governs this codebase. In
particular, `product-reliability.md` holds the failure matrix (F1-F24) that the
Linux port's comments and tests refer to by number — when a comment says "F9b",
that is where the case is written down.

Read them as the *why*. For the *what*, read the code.

| File | What it covers |
| --- | --- |
| `architecture.md` | Module boundaries and the seams between them |
| `product-reliability.md` | The failure matrix, F1-F24 |
| `experience.md` | Pill states, timing, copy |
| `PLAN.md` | The build order the original followed |
| `critique.md` | The reconciliation notes several constants cite |
| `audit-2026-08-17.md` | Findings the code comments refer to as "audit L*" |
| `flow-audit-2026-08-18.md` | Session flow review |
| `latency-audit-2026-08-19.md` | Where the milliseconds went |

Behaviour that differs on Linux is recorded in [../../NOTICE](../../NOTICE)
rather than edited into these files, so they stay a faithful record of what the
original decided.
