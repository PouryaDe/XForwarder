---
name: modularity-and-file-sizing
description: "Balanced modularity and file-sizing standards: prevents monolithic growth without over-splitting into unnecessary micro-files."
always_on: false
trigger: model_decision
---

# Balanced Modularity & File-Sizing Standard

Keep XForwarder cleanly modular and maintainable without fragmenting cohesive logic into unnecessary micro-files.

---

## 1. The Goldilocks Band (Target Sizing)
- **Target Sweet Spot:** **250–600 lines** for Python modules (`core/`), ES modules (`web/js/modules/`), and feature CSS (`web/css/`).
- **Soft Review Threshold (600 lines):** When a module crosses ~600 lines, consider whether a cohesive subdomain should be extracted before adding more logic.
- **No-New-Growth Ceiling (800 lines):** Do **not** append new features, REST endpoint groups, or UI sections onto files already exceeding ~800 lines (e.g., `core/engine.py`, `core/web_server.py`, `core/config_manager.py`, `web/js/modules/rule_modal.js`, `web/css/components.css`). Extract a focused domain module and keep only thin delegation/wiring in the orchestrator.
- **Surgical Bugfixes Exception:** Small fixes or localized patches (<50 lines) in an existing large file should be edited surgically in-place per `large-files-handling.md`—never perform risky big-bang splits during a bugfix.

---

## 2. Anti-Over-Splitting Guardrails (No Micro-File Proliferation)
- **Minimum Viable Module (~120–150 lines):** Do not extract a new file for a 20–80 line helper or single-use function. Keep cohesive helpers inside their owning domain module until they have genuine independent weight.
- **Banned Dumping Grounds:** Never create generic catch-all files like `helpers.py`, `utils2.py`, `common.py`, or `misc.js`. Every module must represent a clear domain concept (e.g., `core/prober.py`, `core/route_quality.py`, `web/js/modules/bulk_edit.js`).
- **Cohesion-First "2-of-3" Split Gate:** Create a new file only when at least **2 of 3** conditions hold:
  1. Distinct domain responsibility, state, or lifecycle.
  2. Meaningful substance (~150+ lines now or clearly growing beyond that).
  3. Clean, **acyclic** dependency boundary (parent/orchestrator imports child; never two-way circular imports).

---

## 3. XForwarder Stack-Specific Rules
- **Bundler-less Frontend (`web/`):** Because `web/` uses native ES6+ modules and CSS without a bundler, excessive tiny JS/CSS files add HTTP request overhead. Group closely related UI sub-views/controls into one cohesive module (200–600 lines) rather than one file per component.
- **Lightweight Python Core (`core/`):** Respect the `<15MB` idle RAM constraint and keep module topology flat or shallow (avoid deep nested packages for 1–2 files).
- **Declarative & Test Exemptions:** Pure translation dictionaries (`web/js/modules/i18n.js`), schema specifications (`core/openapi_spec.py`), and `tests/` suites are exempt from strict line caps unless split naturally by locale or feature area.
