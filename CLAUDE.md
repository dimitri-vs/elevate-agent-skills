# Elevate Agent Skills

Central repository for reusable skills for Claude Code and Codex CLI. Skills are synced to projects using `skill-sync.py`. Both `.claude/skills/` and `.codex/skills/` target directories are supported.

## skill-sync.py Quick Reference

```bash
# List available skills
python skill-sync.py list

# Check sync status across all projects
python skill-sync.py status

# Add a skill to a project
python skill-sync.py add <skill-name> --to "C:\path\to\project\.claude\skills"

# Sync all skills to registered projects (after editing)
python skill-sync.py sync

# Sync a specific skill only
python skill-sync.py sync <skill-name>

# Preview sync without making changes
python skill-sync.py sync --dry-run

# Force overwrite (when target has local edits)
python skill-sync.py sync --force

# Remove a skill registration
python skill-sync.py remove <skill-name> --from "C:\path\to\project\.claude\skills"

# Remove and delete files
python skill-sync.py remove <skill-name> --from "C:\path\to\project\.claude\skills" --delete

# Discover skill directories in a path
python skill-sync.py discover "/path/to/projects"
```

## Status Indicators

- `[OK]` - Target matches source
- `[BEHIND]` - Source updated, target needs sync
- `[LOCAL EDITS]` - Target modified locally (needs `--force`)
- `[CONFLICT]` - Both changed (needs `--force`)
- `[MISSING]` - Target doesn't exist yet

Comparison ignores line endings (CRLF vs LF), so a Windows target that only
differs by newlines reads as `[OK]` rather than a spurious `[CONFLICT]`. Binary
files are still compared byte-for-byte.

If the hashing ever changes again, refresh stored baselines with
`python skill-sync.py sync --rebaseline` — it updates the manifest for installs
that are already in sync and copies nothing. A stale baseline makes the next
source edit look like `[CONFLICT]` instead of `[BEHIND]`, which pushes toward
`--force` for no reason.

## Workflow

1. **Edit skills here** in the skill subdirectories
2. **Sync to projects**: `python skill-sync.py sync`
3. **Commit both repos** if the target project is a separate git repo

## Codex CLI Support

Codex reads the **same physical files** as Claude Code: `~/.agents/skills/<name>` is a directory junction into `~/.claude/skills/<name>`. So a `skill-sync.py sync` is live in Codex immediately - there is no Codex-specific sync to build.

- **New skill name** needs its junction created once:
  `New-Item -ItemType Junction -Path "$HOME\.agents\skills\<name>" -Target "$HOME\.claude\skills\<name>"`
- **Never** register `~/.agents/skills` as a skill-sync target. Copies there are invisible to both the repo and the junction - that caused a silent drift Jun-Aug 2026.
- **Invocation is `$skill-name`**, not `/skill-name`. `/` only lists Codex built-ins and will never autocomplete a skill, which is the usual "my synced skill is missing" false alarm.
- **Don't junction Claude-bound skills** - ones that walk Claude session JSONLs, edit Desktop routines, need a Claude-only MCP, or assume subagent fan-out (Codex has none).

## Local / Private Skills

The `local/` directory is gitignored and holds skills with personal or proprietary content. `skill-sync.py` scans both root and `local/` automatically — local skills show a `[local]` tag in `list` output and sync identically to public ones.

**Subagents:** `~/.claude/agents` is a directory junction into `local/agents/` (since 2026-12-04), so agent definitions are versioned in the nested private repo and edits are live immediately - no sync step. Each agent keeps a `<name>.WHY.md` beside it (protected lines + change log); maintainer files there must never get a `name:` frontmatter, because Claude Code scans the folder recursively and would load them as agents.

`local/` may contain its own nested git repo (invisible to this repo) for private version history. If `local/.git` exists, commit it whenever you edit a local skill or back-port live edits into one — same "commit both repos" habit as the Workflow above.

## Syncing Safely

**Never run `sync --force` without user confirmation.** The `--force` flag overwrites local edits at target locations, and those targets (e.g., `~/.claude/skills/`, Obsidian Vault) are typically not git repos — there's no version history to recover from.

When `status` or `sync` reports `[LOCAL EDITS]`:

1. **Read the target file first** to understand what changed locally.
2. **Compare against the source** — the local edits may be improvements (bug fixes, prompt refinements discovered during real usage) that should be propagated back to the source, not discarded.
3. If the local edits are better: update the source in `elevate-agent-skills`, then `sync` (no force needed since source is now newer).
4. If the local edits are stale or wrong: confirm with the user before running `sync --force`.

Recovery from an accidental `--force` requires mining Claude Code session JSONL transcripts or restoring from Kopia backups — both are slow and not guaranteed.

## Adding a New Skill

1. Create directory: `<skill-name>/` (or `local/<skill-name>/` for private skills)
2. Add `SKILL.md` with frontmatter (`name`, `description`)
3. Register: `python skill-sync.py add <skill-name> --to "..."`
4. Global skill that should reach Codex? Add its junction once - see [Codex CLI Support](#codex-cli-support).
