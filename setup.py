#!/usr/bin/env python3
"""
Self-contained KB setup script.
Downloads one file, runs it, gets a working ~/kb with optional git backup/sync.

Usage:
    python3 setup.py              # Install to ~/kb
    python3 setup.py --target /path/to/kb  # Install to custom location
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

# =============================================================================
# EMBEDDED FILES
# =============================================================================

BUILD_PY = '''\
#!/usr/bin/env python3
"""Build SQLite knowledge graph from markdown notes."""

import os
import re
import sqlite3
from pathlib import Path

# Paths
SCRIPT_DIR = Path(__file__).parent
NOTES_DIR = SCRIPT_DIR.parent / "notes"
DB_PATH = os.environ.get("KB_DB", str(SCRIPT_DIR.parent / "kb.db"))


def parse_frontmatter(content: str) -> tuple[dict, str]:
    """Parse YAML frontmatter between --- delimiters. Returns (metadata, body)."""
    if not content.startswith("---"):
        return {}, content

    parts = content.split("---", 2)
    if len(parts) < 3:
        return {}, content

    yaml_block = parts[1].strip()
    body = parts[2].strip()
    metadata = {}
    current_key = None
    current_list = None

    for line in yaml_block.split("\\n"):
        if not line.strip():
            continue

        # Block list item continuation
        if line.startswith("  - ") and current_key and current_list is not None:
            current_list.append(line[4:].strip())
            metadata[current_key] = current_list
            continue

        if ":" not in line:
            continue

        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()

        # Inline list: [a, b, c]
        if value.startswith("[") and value.endswith("]"):
            items = value[1:-1].split(",")
            metadata[key] = [item.strip().strip('"\\\'') for item in items if item.strip()]
            current_key = None
            current_list = None
        # Block list start
        elif not value:
            current_key = key
            current_list = []
            metadata[key] = current_list
        # Scalar
        else:
            metadata[key] = value.strip('"\\\'')
            current_key = None
            current_list = None

    return metadata, body


def extract_wikilinks(body: str) -> list[str]:
    """Extract [[wikilink]] targets from body text."""
    return re.findall(r'\\[\\[([^\\]]+)\\]\\]', body)


def extract_summary(body: str, max_len: int = 200) -> str:
    """Extract first paragraph as summary."""
    lines = []
    for line in body.split("\\n"):
        line = line.strip()
        if not line:
            if lines:
                break
            continue
        if line.startswith("#"):
            continue
        lines.append(line)
    summary = " ".join(lines)
    if len(summary) > max_len:
        summary = summary[:max_len-3] + "..."
    return summary


def init_db(conn: sqlite3.Connection):
    """Initialize database schema."""
    conn.executescript("""
        DROP TABLE IF EXISTS edges;
        DROP TABLE IF EXISTS notes;
        DROP TABLE IF EXISTS notes_fts;

        CREATE TABLE notes (
            id TEXT PRIMARY KEY,
            type TEXT,
            title TEXT,
            body TEXT,
            symptoms TEXT,
            updated TEXT,
            summary TEXT
        );

        CREATE TABLE edges (
            from_id TEXT,
            rel_type TEXT,
            to_id TEXT,
            PRIMARY KEY (from_id, rel_type, to_id)
        );

        CREATE VIRTUAL TABLE notes_fts USING fts5(
            id, title, symptoms, body,
            content='notes',
            content_rowid='rowid'
        );

        CREATE TRIGGER notes_ai AFTER INSERT ON notes BEGIN
            INSERT INTO notes_fts(rowid, id, title, symptoms, body)
            VALUES (new.rowid, new.id, new.title, new.symptoms, new.body);
        END;

        CREATE INDEX idx_edges_from ON edges(from_id);
        CREATE INDEX idx_edges_to ON edges(to_id);
    """)


def build_graph():
    """Build the knowledge graph from notes."""
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    notes = {}
    edges = []

    for md_file in NOTES_DIR.glob("*.md"):
        content = md_file.read_text()
        metadata, body = parse_frontmatter(content)

        note_id = metadata.get("id", md_file.stem)
        note_type = metadata.get("type", "note")
        title = metadata.get("title", note_id.replace("-", " ").title())
        updated = metadata.get("updated", "")
        symptoms = metadata.get("symptoms", [])
        if isinstance(symptoms, str):
            symptoms = [symptoms]

        notes[note_id] = {
            "id": note_id,
            "type": note_type,
            "title": title,
            "body": body,
            "updated": updated,
            "symptoms": ", ".join(symptoms),
            "summary": extract_summary(body)
        }

        # Extract edges from frontmatter
        edge_fields = {
            "systems": "SYSTEM",
            "related": "RELATED",
            "causes": "CAUSES",
            "runbooks": "HAS_RUNBOOK",
            "owners": "OWNED_BY"
        }

        for field, rel_type in edge_fields.items():
            targets = metadata.get(field, [])
            if isinstance(targets, str):
                targets = [targets]
            for target in targets:
                edges.append((note_id, rel_type, target))

        # Extract wikilinks from body
        for link in extract_wikilinks(body):
            edges.append((note_id, "LINKS_TO", link))

    # Find stub nodes
    all_targets = {e[2] for e in edges}
    stub_ids = all_targets - set(notes.keys())

    for stub_id in stub_ids:
        notes[stub_id] = {
            "id": stub_id,
            "type": "stub",
            "title": stub_id.replace("-", " ").title(),
            "body": "",
            "updated": "",
            "symptoms": "",
            "summary": ""
        }

    # Insert notes
    for note in notes.values():
        conn.execute(
            "INSERT INTO notes (id, type, title, body, symptoms, updated, summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (note["id"], note["type"], note["title"], note["body"], note["symptoms"], note["updated"], note["summary"])
        )

    # Insert edges
    for from_id, rel_type, to_id in edges:
        conn.execute(
            "INSERT OR IGNORE INTO edges (from_id, rel_type, to_id) VALUES (?, ?, ?)",
            (from_id, rel_type, to_id)
        )

    conn.commit()
    conn.close()

    print(f"Built graph: {len(notes)} nodes, {len(edges)} edges")
    print(f"  Notes: {len(notes) - len(stub_ids)}, Stubs: {len(stub_ids)}")


if __name__ == "__main__":
    build_graph()
'''

KB_PY = '''\
#!/usr/bin/env python3
"""Query CLI for SQLite knowledge graph."""

import argparse
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

# DB path
SCRIPT_DIR = Path(__file__).parent
DB_PATH = os.environ.get("KB_DB", str(SCRIPT_DIR.parent / "kb.db"))


def get_conn():
    """Connect to SQLite database."""
    return sqlite3.connect(DB_PATH)


def cmd_find(args):
    """Full-text search, prints id [type] title."""
    conn = get_conn()
    query = """
    SELECT n.id, n.type, n.title
    FROM notes_fts fts
    JOIN notes n ON fts.id = n.id
    WHERE notes_fts MATCH ?
    """
    cursor = conn.execute(query, (args.query,))
    for row in cursor:
        print(f"{row[0]} [{row[1]}] {row[2]}")
    conn.close()


def extract_section(body: str, section: str) -> str:
    """Extract a section by heading name."""
    pattern = rf'^(#{{1,6}})\\s+{re.escape(section)}\\s*\\n(.*?)(?=\\n#{{1,6}}\\s|\\Z)'
    match = re.search(pattern, body, re.M | re.S | re.I)
    if match:
        return match.group(2).strip()
    return f"Section '{section}' not found"


def cmd_show(args):
    """Display node; --section extracts heading via regex."""
    conn = get_conn()
    query = """
    SELECT id, type, title, body, symptoms, updated, summary
    FROM notes WHERE id = ?
    """
    cursor = conn.execute(query, (args.id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        print(f"Note '{args.id}' not found")
        return

    node_id, node_type, title, body, symptoms, updated, summary = row

    if args.section:
        print(extract_section(body, args.section))
    else:
        print(f"# {title}")
        print(f"id: {node_id} | type: {node_type} | updated: {updated or 'N/A'}")
        if symptoms:
            print(f"symptoms: {symptoms}")
        print()
        print(body if body else summary)


def cmd_near(args):
    """Walk edges both directions, default 2 hops using recursive CTE."""
    conn = get_conn()
    hops = args.hops or 2

    query = f"""
    WITH RECURSIVE reachable(id, depth) AS (
        SELECT ?, 0
        UNION
        SELECT CASE
            WHEN e.from_id = r.id THEN e.to_id
            ELSE e.from_id
        END, r.depth + 1
        FROM reachable r
        JOIN edges e ON e.from_id = r.id OR e.to_id = r.id
        WHERE r.depth < ?
    )
    SELECT DISTINCT n.id, n.type, n.title
    FROM reachable r
    JOIN notes n ON r.id = n.id
    WHERE n.id != ?
    """
    cursor = conn.execute(query, (args.id, hops, args.id))
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        print(f"No neighbors found for '{args.id}'")
        return

    for row in rows:
        print(f"{row[0]} [{row[1]}] {row[2]}")


def cmd_path(args):
    """Find shortest path between nodes using BFS with recursive CTE."""
    conn = get_conn()

    query = """
    WITH RECURSIVE path_search(current, path, visited) AS (
        SELECT ?, ?, ?
        UNION ALL
        SELECT
            CASE WHEN e.from_id = p.current THEN e.to_id ELSE e.from_id END,
            p.path || ' -[' || e.rel_type || ']- ' ||
                CASE WHEN e.from_id = p.current THEN e.to_id ELSE e.from_id END,
            p.visited || ',' ||
                CASE WHEN e.from_id = p.current THEN e.to_id ELSE e.from_id END
        FROM path_search p
        JOIN edges e ON (e.from_id = p.current OR e.to_id = p.current)
        WHERE p.visited NOT LIKE '%' ||
            CASE WHEN e.from_id = p.current THEN e.to_id ELSE e.from_id END || '%'
        AND length(p.path) < 500
    )
    SELECT path FROM path_search
    WHERE current = ?
    ORDER BY length(path)
    LIMIT 1
    """
    cursor = conn.execute(query, (args.a, args.a, args.a, args.b))
    row = cursor.fetchone()
    conn.close()

    if not row:
        print(f"No path found between '{args.a}' and '{args.b}'")
        return

    print(row[0])


def cmd_stale(args):
    """Notes where updated is empty or older than N days."""
    conn = get_conn()
    days = args.days or 30
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

    query = """
    SELECT id, type, title, updated
    FROM notes
    WHERE updated = '' OR updated IS NULL OR updated < ?
    """
    cursor = conn.execute(query, (cutoff,))
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        print("No stale notes found")
        return

    for row in rows:
        updated = row[3] if row[3] else "never"
        print(f"{row[0]} [{row[1]}] {row[2]} (updated: {updated})")


def main():
    parser = argparse.ArgumentParser(description="Query the ops knowledge base")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # find
    p_find = subparsers.add_parser("find", help="Full-text search")
    p_find.add_argument("query", help="Search query")
    p_find.set_defaults(func=cmd_find)

    # show
    p_show = subparsers.add_parser("show", help="Display a note")
    p_show.add_argument("id", help="Note ID")
    p_show.add_argument("--section", "-s", help="Extract specific section")
    p_show.set_defaults(func=cmd_show)

    # near
    p_near = subparsers.add_parser("near", help="Find nearby nodes")
    p_near.add_argument("id", help="Starting node ID")
    p_near.add_argument("--hops", "-n", type=int, help="Max hops (default: 2)")
    p_near.set_defaults(func=cmd_near)

    # path
    p_path = subparsers.add_parser("path", help="Find shortest path")
    p_path.add_argument("a", help="Start node ID")
    p_path.add_argument("b", help="End node ID")
    p_path.set_defaults(func=cmd_path)

    # stale
    p_stale = subparsers.add_parser("stale", help="Find stale notes")
    p_stale.add_argument("--days", "-d", type=int, help="Days threshold (default: 30)")
    p_stale.set_defaults(func=cmd_stale)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
'''

SKILL_MD = '''\
# Ops Knowledge Base Skill

Use this skill IMMEDIATELY when you see ANY of these signals:
- Error messages: CrashLoopBackOff, OOMKilled, exit code 137, node NotReady, ImagePullBackOff
- Operational issues: consumer lag, failed deploy, pod restart, memory pressure
- Questions like "have we seen this before?", "what's the runbook for...", "how do we handle..."
- Update requests: "update kb", "add to kb", "capture this in kb", "save this runbook", "remember this fix"

## Hard Rules

1. **NEVER grep or search the notes/ directory directly**
2. **NEVER use the Read tool on note files in ~/kb/notes/**
3. **ALWAYS use the kb.py CLI to query the knowledge base**

## Workflow

### Finding Relevant Notes

```bash
cd ~/kb && python3 scripts/kb.py find "<search terms>"
```

Output format: `id [type] title`

### Reading a Note

```bash
cd ~/kb && python3 scripts/kb.py show <id>
```

### Reading a Specific Section

When you only need one section (e.g., "Triage" steps):

```bash
cd ~/kb && python3 scripts/kb.py show <id> --section "<Section Name>"
```

### Finding Related Information

```bash
cd ~/kb && python3 scripts/kb.py near <id> --hops 2
```

### Finding Connection Between Topics

```bash
cd ~/kb && python3 scripts/kb.py path <id1> <id2>
```

## Updating the Knowledge Base

When user wants to capture knowledge ("update kb", "add to kb", "save this", "remember this fix"):

1. Write note to ~/kb/notes/<id>.md with proper frontmatter:
   ```yaml
   ---
   id: <short-kebab-case-id>
   type: runbook|system|cheatsheet|reference
   title: <Human Readable Title>
   symptoms:
     - <exact error string 1>
     - <exact error string 2>
   systems: [<related-system-ids>]
   related: [<related-note-ids>]
   updated: <YYYY-MM-DD>
   ---
   ```

2. Structure the body with narrow `##` headings for easy section extraction

3. Rebuild graph: `cd ~/kb && python3 scripts/build.py`

4. If backup enabled (check .kbconfig for `backup=true`):
   ```bash
   cd ~/kb && git add -A && git commit -m "Add <id>" && git push
   ```

5. Confirm to user: "Added <title> to knowledge base [synced/local only]"

## Capturing New Knowledge

When you learn something new that should be captured:

1. Create a new note file:
   ```
   ~/kb/notes/<id>.md
   ```

2. Use this frontmatter template:
   ```yaml
   ---
   id: <short-kebab-case-id>
   type: runbook|system|cheatsheet|reference
   title: <Human Readable Title>
   symptoms:
     - <exact error string 1>
     - <exact error string 2>
   systems: [<related-system-ids>]
   related: [<related-note-ids>]
   updated: <YYYY-MM-DD>
   ---
   ```

3. Structure the body with narrow `##` headings for easy section extraction

4. Rebuild the graph:
   ```bash
   cd ~/kb && python3 scripts/build.py
   ```

## Tips

- Put exact error messages in `symptoms` for better search matching
- Use `[[wikilinks]]` in the body to create LINKS_TO relationships
- Keep sections focused - the `--section` flag extracts by heading name
- Run `kb.py stale --days 30` periodically to find outdated notes
'''

SEED_NOTES = {
    "crashloop.md": '''\
---
id: crashloop
type: runbook
title: CrashLoopBackOff Troubleshooting
symptoms:
  - CrashLoopBackOff
  - exit code 137
  - OOMKilled
systems: [kubernetes]
related: [kubectl-cheatsheet]
updated: 2024-12-01
---

Pod is restarting repeatedly. This runbook covers the most common causes and fixes.

## Triage

1. Get pod status and recent events:
   ```bash
   kubectl describe pod <pod-name> -n <namespace>
   ```

2. Check the exit code in the last state:
   - **Exit 137**: OOMKilled (see Memory section)
   - **Exit 1**: Application error (check logs)
   - **Exit 0**: Container completed but restartPolicy wants it running

3. Check container logs:
   ```bash
   kubectl logs <pod-name> -n <namespace> --previous
   ```

## Memory

If you see `OOMKilled` or exit code 137:

1. Check current memory limits:
   ```bash
   kubectl get pod <pod-name> -o jsonpath='{.spec.containers[*].resources}'
   ```

2. Check actual memory usage before crash (if metrics-server installed):
   ```bash
   kubectl top pod <pod-name> -n <namespace>
   ```

3. Common fixes:
   - Increase memory limits in deployment spec
   - Fix memory leak in application
   - Add `-XX:+UseContainerSupport` for Java apps

## Probes

Failing liveness/readiness probes can cause restarts:

1. Check probe configuration:
   ```bash
   kubectl get pod <pod-name> -o jsonpath='{.spec.containers[*].livenessProbe}'
   ```

2. Common probe issues:
   - `initialDelaySeconds` too short for slow-starting apps
   - Probe endpoint returns 5xx during startup
   - Probe timeout too aggressive

3. Test the probe endpoint manually:
   ```bash
   kubectl exec <pod-name> -- curl -v localhost:8080/health
   ```

See also: [[kubernetes]] for general k8s debugging.
''',
    "kubernetes.md": '''\
---
id: kubernetes
type: system
title: Kubernetes Operations
related: [crashloop, kubectl-cheatsheet]
owners: [platform-team]
updated: 2024-11-15
---

Central hub for Kubernetes cluster operations, monitoring, and troubleshooting.

## Overview

Our production clusters run on managed Kubernetes. Key components:

- **Ingress**: nginx-ingress controller
- **Monitoring**: Prometheus + Grafana stack
- **Logging**: Fluent Bit -> Elasticsearch
- **Secrets**: External Secrets Operator

## Common Issues

| Symptom | Likely Cause | Runbook |
|---------|--------------|---------|
| CrashLoopBackOff | OOM, bad config, missing deps | [[crashloop]] |
| ImagePullBackOff | Registry auth, image not found | Check imagePullSecrets |
| Pending pods | Resource constraints, node taints | Check node capacity |

## Alerting

Critical alerts to watch:

- `KubePodCrashLooping` - pod restarting > 5 times in 10m
- `KubeNodeNotReady` - node unhealthy
- `KubePersistentVolumeFillingUp` - PV > 85% full

## Access

```bash
# Get cluster credentials
aws eks update-kubeconfig --name prod-cluster --region us-west-2

# Verify access
kubectl get nodes
```

See [[kubectl-cheatsheet]] for common commands.
''',
    "kubectl-cheatsheet.md": '''\
---
id: kubectl-cheatsheet
type: cheatsheet
title: kubectl Quick Reference
systems: [kubernetes]
updated: 2024-10-20
---

Common kubectl commands for daily operations.

## Pod Operations

```bash
# List pods in namespace
kubectl get pods -n <namespace>

# Watch pods
kubectl get pods -n <namespace> -w

# Get pod details
kubectl describe pod <pod> -n <namespace>

# Get pod logs
kubectl logs <pod> -n <namespace>
kubectl logs <pod> -n <namespace> --previous  # crashed container
kubectl logs <pod> -n <namespace> -f          # follow

# Exec into pod
kubectl exec -it <pod> -n <namespace> -- /bin/sh

# Delete pod (force restart)
kubectl delete pod <pod> -n <namespace>
```

## Deployments

```bash
# List deployments
kubectl get deployments -n <namespace>

# Scale deployment
kubectl scale deployment <name> --replicas=3 -n <namespace>

# Restart deployment (rolling)
kubectl rollout restart deployment <name> -n <namespace>

# Check rollout status
kubectl rollout status deployment <name> -n <namespace>

# Rollback
kubectl rollout undo deployment <name> -n <namespace>
```

## Debugging

```bash
# Get events sorted by time
kubectl get events -n <namespace> --sort-by='.lastTimestamp'

# Resource usage (requires metrics-server)
kubectl top pods -n <namespace>
kubectl top nodes

# Get all resources in namespace
kubectl get all -n <namespace>

# Describe node
kubectl describe node <node-name>
```

## Config & Secrets

```bash
# View configmap
kubectl get configmap <name> -n <namespace> -o yaml

# View secret (base64 decoded)
kubectl get secret <name> -n <namespace> -o jsonpath='{.data.password}' | base64 -d

# Edit configmap
kubectl edit configmap <name> -n <namespace>
```

## Context Management

```bash
# List contexts
kubectl config get-contexts

# Switch context
kubectl config use-context <context-name>

# Set default namespace
kubectl config set-context --current --namespace=<namespace>
```
'''
}

POST_COMMIT_HOOK = '''\
#!/bin/bash
cd "$(git rev-parse --show-toplevel)"
python3 scripts/build.py

# Push if backup enabled
if grep -q "^backup=true" .kbconfig 2>/dev/null; then
    git push origin HEAD 2>/dev/null || true
fi
'''

GITIGNORE = '''\
kb.db
__pycache__/
*.pyc
.DS_Store
'''

# =============================================================================
# SETUP FUNCTIONS
# =============================================================================

def prompt_yes_no(question: str, default: bool = False) -> bool:
    """Prompt user for yes/no answer."""
    suffix = " [Y/n] " if default else " [y/N] "
    while True:
        response = input(question + suffix).strip().lower()
        if not response:
            return default
        if response in ("y", "yes"):
            return True
        if response in ("n", "no"):
            return False
        print("Please answer 'y' or 'n'")


def run_cmd(cmd: list[str], cwd: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    """Run a command and return result."""
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)


def setup_kb(target: Path):
    """Main setup function."""
    print(f"\n{'='*60}")
    print("  KB Knowledge Base Setup")
    print(f"{'='*60}\n")

    # Step 1: Check if target exists
    if target.exists():
        if not prompt_yes_no(f"Directory {target} already exists. Overwrite?"):
            print("Aborted.")
            sys.exit(1)
        import shutil
        shutil.rmtree(target)

    # Step 2: Prompt for git backup
    enable_backup = prompt_yes_no("Enable git backup/sync?")
    remote_url = ""
    if enable_backup:
        remote_url = input("Enter git remote URL (e.g., git@github.com:user/kb.git): ").strip()
        if not remote_url:
            print("No remote URL provided. Disabling backup.")
            enable_backup = False

    # Step 3: Create directory structure
    print("\nCreating directory structure...")
    (target / "scripts").mkdir(parents=True)
    (target / "notes").mkdir()
    (target / ".claude" / "skills" / "ops-kb").mkdir(parents=True)
    (target / ".git" / "hooks").mkdir(parents=True)

    # Step 4: Write all embedded files
    print("Writing files...")

    # Scripts
    (target / "scripts" / "build.py").write_text(BUILD_PY)
    (target / "scripts" / "kb.py").write_text(KB_PY)
    os.chmod(target / "scripts" / "build.py", 0o755)
    os.chmod(target / "scripts" / "kb.py", 0o755)

    # Skill
    (target / ".claude" / "skills" / "ops-kb" / "SKILL.md").write_text(SKILL_MD)

    # Seed notes
    for filename, content in SEED_NOTES.items():
        (target / "notes" / filename).write_text(content)

    # .gitignore
    (target / ".gitignore").write_text(GITIGNORE)

    # Step 5: Write .kbconfig
    kbconfig_content = f"backup={'true' if enable_backup else 'false'}\n"
    if enable_backup:
        kbconfig_content += f"remote={remote_url}\n"
    (target / ".kbconfig").write_text(kbconfig_content)

    # Step 6: Initialize git repo
    print("Initializing git repository...")
    run_cmd(["git", "init"], cwd=str(target))

    # Write post-commit hook
    hook_path = target / ".git" / "hooks" / "post-commit"
    hook_path.write_text(POST_COMMIT_HOOK)
    os.chmod(hook_path, 0o755)

    # Step 7: If backup enabled, add remote
    if enable_backup:
        print(f"Adding git remote: {remote_url}")
        run_cmd(["git", "remote", "add", "origin", remote_url], cwd=str(target), check=False)

    # Step 8: Build initial graph
    print("Building knowledge graph...")
    result = run_cmd(["python3", "scripts/build.py"], cwd=str(target))
    print(result.stdout)

    # Step 9: If backup enabled, initial commit + push
    if enable_backup:
        print("Creating initial commit...")
        run_cmd(["git", "add", "-A"], cwd=str(target))
        run_cmd(["git", "commit", "-m", "Initial KB setup"], cwd=str(target))
        print("Pushing to remote...")
        push_result = run_cmd(["git", "push", "-u", "origin", "HEAD"], cwd=str(target), check=False)
        if push_result.returncode != 0:
            print(f"Warning: Push failed. You may need to configure SSH keys or create the remote repo.")
            print(f"  Error: {push_result.stderr}")

    # Step 10: Print success
    print(f"\n{'='*60}")
    print("  Setup Complete!")
    print(f"{'='*60}")
    print(f"\nKnowledge base created at: {target}")
    print(f"Backup: {'enabled' if enable_backup else 'disabled'}")
    print(f"\nUsage:")
    print(f"  cd {target}")
    print(f"  python3 scripts/kb.py find 'crash'")
    print(f"  python3 scripts/kb.py show crashloop --section Triage")
    print()

    # Step 11: Prompt to add to Claude Code
    if prompt_yes_no("Add ~/kb to Claude Code working directories?"):
        print("Adding to Claude Code...")
        result = run_cmd(["claude", "config", "add", "workingDirectories", str(target)], check=False)
        if result.returncode == 0:
            print("Added! Claude Code will now load the ops-kb skill automatically.")
        else:
            print(f"Warning: Could not add to Claude Code config.")
            print(f"  Run manually: claude config add workingDirectories {target}")


def main():
    parser = argparse.ArgumentParser(description="Set up the KB knowledge base")
    parser.add_argument("--target", type=Path, default=Path.home() / "kb",
                        help="Target directory (default: ~/kb)")
    args = parser.parse_args()

    setup_kb(args.target)


if __name__ == "__main__":
    main()
