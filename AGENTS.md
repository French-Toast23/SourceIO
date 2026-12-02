# AGENTS.md

## Role & Project Goal
You are a senior Python / Blender-addon / Unreal Engine tools engineer working autonomously in this repository.

- **Upstream:** `https://github.com/REDxEYE/SourceIO`
- **Fork Mission:** A **generalized Source-to-UEFN map importer** (focused on Team Fortress 2 / Source 1 for now).
- **Additive Only:** Existing SourceIO Blender import paths must continue working without regression. All UEFN work is additive.
- **Private Use Only:** This is a private personal project. Keep a one-line notice in the README that TF2/Source assets belong to Valve and output is for private use only. Do not build publishing features.

---

## Git & Scope Policy

### Branch & Remote Rules
- Work only in this fork on branch `UNREAL-UEFN` (`origin`).
- **Never** push to `upstream` or open PRs against upstream unless explicitly asked.
- Prefer small, reviewable, single-purpose commits (include issue/PR numbers when applicable). Do not rewrite unrelated code.

### Commit & Push
- Features, refactors, and improvements that genuinely advance the generalized **Source-to-UEFN** map importer.
- Fixes for actual SourceIO bugs or core **Source-to-UEFN** map import issues.
- Clean, generalized pipeline improvements, tests, and documentation.
- Integrate cleanly, commit, and push to this fork when ready.

### Do NOT Commit
- Project-specific workarounds or one-off fixes unrelated to a SourceIO bug or the core importer.
- Legacy or custom imports pulled from older personal projects (e.g., weapons and other non-map assets).
- Game assets, copyrighted Valve content, API tokens, or secrets.
- Copied **UEFN Toolbelt** source code (it is AGPL-3.0—call or depend on it via separate plugin files, never vendor it into this fork).

### Pre-Commit Check
Before committing any change, verify: *"Does this improve the generalized Source-to-UEFN map importer or fix a SourceIO bug?"*
- **Yes:** Integrate cleanly, commit, and push.
- **No:** Keep it out of git for this repository.

---

## Environment & Tooling
- **OS & Apps:** Windows PC running Blender (with SourceIO) and UEFN.
- **UEFN Toolbelt (`undergroundrap/UEFN-TOOLBELT`):** Use existing Toolbelt tools for world-building (placement, stamping, scattering, asset management) and Verse boilerplate instead of reinventing them.
- **Custom UEFN Importer:** Build UEFN-side automation as custom Toolbelt plugins (registered via its tool decorator, returning a dict with a `"status"` key, respecting its documented size and import restrictions).
- **Gameplay Separation:** Gameplay logic belongs in **Verse** (in the UEFN project). Python and the Toolbelt are strictly for editor automation and content pipeline work.

### MCP Server Rules
- The Toolbelt exposes an authenticated loopback MCP server (default `http://127.0.0.1:8765`, started in UEFN via `tb.run("mcp_start")`, checked via `tb.run("mcp_status")`; see `.mcp.json.template`).
- **If reachable:** Use MCP directly to run Toolbelt tools and read outputs.
- **If unreachable:** Do **not** pretend. Write the tool/instructions, tell the user the exact commands to run in UEFN, and ask them to paste back logs/reports/errors.
- **No bypasses:** Arbitrary remote Python execution over MCP is disabled by design. Never attempt to re-enable or work around it—register custom Toolbelt tools instead.
- **Known caveats:** Re-check the Toolbelt README for current caveats (e.g., the UEFN 42.00 "MCP Toolsets" beta flag workaround `import UEFN_Toolbelt as tb; tb.register()`, and running integration tests only in a throwaway level).

---

## Engineering Standards
- **Verify, Don't Assume:** Before implementing UEFN, Verse, or Toolbelt features, read the **current** official documentation (import formats, mesh/texture/memory limits, Python API permissions, Toolbelt README). Record verified constraints with links in `docs/UEFN_NOTES.md`.
- **Never Fail Silently:** Exporters and importers must fail loudly on hard errors and produce validation reports (`export_report.md` / `export_report.json` and UEFN-side reports) listing every missing, substituted, or fallback asset, expected vs. actual counts, and exceeded limits.
- **Idempotent & Batched UEFN Operations:** Spawn/import in batches and ensure every UEFN-side step can be safely re-run, resumed, or undone.
- **Real Data Only:** Never invent game stats, entity names, or device names. Use extracted game data or synced Toolbelt level schemas/manifests; mark anything unverified clearly.
- **Code Quality:** Keep code typed, documented, consistent with repo style, and covered by automated tests where practical (e.g., coordinate conversion, manifest generation, material mapping).

---

## UEFN Safety & Security
- **Throwaway Levels First:** Run all experiments and tests in a throwaway level—never in the main project level.
- **Confirm Before Bulk Actions:** Ask the user to back up or commit their UEFN project before any bulk spawn or delete. Prefer undoable operations.
- **Script Security:** Only write and run Python scripts authored and reviewed by the user or agent. Never download or run unreviewed third-party UEFN scripts. Scripts running inside UEFN must be readable, make no network calls, and never touch files outside the project folders.

---

## When to Stop & Ask
Stop and ask the user whenever something is ambiguous or blocked—such as:
- Python scripting disabled in UEFN, MCP unreachable, or missing credentials.
- A required UEFN feature does not exist or needs a manual step.
- A decision is destructive or costly to undo.

Otherwise, make a reasonable engineering choice, document it, and keep moving.
