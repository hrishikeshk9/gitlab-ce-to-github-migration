"""
REST API server for the migration UI.

Provides endpoints to:
  - POST /api/migrate              — start a migration (returns migration ID)
  - POST /api/rollback             — delete repos/teams created on GitHub
  - GET  /api/status               — current (legacy) migration state
  - GET  /api/migrations           — list ALL migrations (active + history)
  - GET  /api/migrations/<id>      — single migration detail
  - GET  /api/migrations/<id>/events — SSE stream for a specific migration
  - GET  /api/events               — SSE stream (global, all migrations)
  - GET  /health                   — liveness probe

Runs as a lightweight Flask-style server using only the stdlib
(http.server + threading) so there are zero extra dependencies.
"""

import http.server
import json
import logging
import os
import queue
import socketserver
import threading
import time
import traceback
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

# ---------------------------------------------------------------------------
# We import our own stages so we can drive them from the API
# ---------------------------------------------------------------------------
from migration_framework.stages.discovery import DiscoveryStage, GitLabClient
from migration_framework.stages.user_migration import UserMigrationStage, GitHubClient
from migration_framework.stages.repo_migration import RepoMigrationStage
from migration_framework.stages.cicd_migration import CICDMigrationStage
from migration_framework.stages.validation import ValidationStage
from migration_framework.stages.review_gate import ReviewGateStage

logger = logging.getLogger("migration_api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")

# ---------------------------------------------------------------------------
# Persistence file for migration history
# ---------------------------------------------------------------------------
import tempfile as _tempfile
_DATA_DIR = os.environ.get("MIGRATION_DATA_DIR", os.path.join(_tempfile.gettempdir(), "migration_data"))
HISTORY_FILE = Path(os.environ.get("MIGRATION_HISTORY_FILE", os.path.join(_DATA_DIR, "migration_history.json")))
_DEFAULT_OUTPUT_DIR = os.environ.get("MIGRATION_OUTPUT_DIR", os.path.join(_DATA_DIR, "output"))
MAX_LOG = 500

# ---------------------------------------------------------------------------
# Migration Registry — tracks ALL migrations (active + historical)
# ---------------------------------------------------------------------------
_lock = threading.Lock()

# Dict of migration_id -> migration record
_migrations: dict[str, dict] = {}

# Resume events — keyed by migration_id, set when human clicks "Resume"
_resume_events: dict[str, threading.Event] = {}

# Stop events — keyed by migration_id, set when user clicks "Stop"
_stop_events: dict[str, threading.Event] = {}

# Legacy single-state (kept for backward compat with migrate.html)
_migration_state = {
    "running": False,
    "stage": None,
    "progress": 0,
    "stages_done": [],
    "stages_skipped": [],
    "stages_total": ["discovery", "cicd", "review_gate", "users", "repos", "validation"],
    "log": [],
    "error": None,
    "config": None,
    "migrated_repos": [],
    "migrated_teams": [],
}

# SSE subscribers — global (all events)
_sse_global_subscribers: list[queue.Queue] = []
# SSE subscribers per migration id
_sse_migration_subscribers: dict[str, list[queue.Queue]] = {}

# ---------------------------------------------------------------------------
# Assessment Registry — tracks standalone migration assessments
# ---------------------------------------------------------------------------
_assessments: dict[str, dict] = {}
_assessment_sse_subscribers: dict[str, list[queue.Queue]] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_migration(body: dict) -> dict:
    """Create a new migration record and register it."""
    mid = str(uuid.uuid4())[:8]
    dest_type = body.get("github_dest_type", "org")
    gh_target = body.get("github_org", "") or body.get("github_username", "")
    record = {
        "id": mid,
        "status": "queued",         # queued | running | completed | failed | cancelled
        "source": body.get("gitlab_url", "http://localhost:8929"),
        "source_group": body.get("gitlab_group", "(all)"),
        "target": gh_target,
        "target_type": dest_type,
        "dry_run": body.get("dry_run", False),
        "stages_requested": body.get("stages", ALL_STAGES) or ALL_STAGES,
        "stages_done": [],
        "stages_skipped": [],
        "stage": None,
        "progress": 0,
        "log": [],
        "error": None,
        "created_at": _now_iso(),
        "started_at": None,
        "finished_at": None,
        "migrated_repos": [],
        "migrated_teams": [],
        "stage_reports": {},   # per-stage summary reports (stage_name → dict)
    }
    with _lock:
        _migrations[mid] = record
        _sse_migration_subscribers[mid] = []
    _save_history()
    _emit_global("migration_created", {"id": mid, "record": _safe_record(record)})
    return record


def _safe_record(rec: dict) -> dict:
    """Return a copy safe for JSON serialization (no config/tokens)."""
    r = dict(rec)
    r.pop("config", None)
    r.pop("_body", None)
    return r


def _save_history():
    """Persist migration registry to disk (JSON file)."""
    try:
        with _lock:
            data = []
            for rec in _migrations.values():
                data.append(_safe_record(rec))
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_FILE.write_text(json.dumps(data, indent=2))
    except Exception as exc:
        logger.warning("Failed to save history: %s", exc)


def _load_history():
    """Load migration history from disk on startup."""
    if not HISTORY_FILE.exists():
        return
    try:
        data = json.loads(HISTORY_FILE.read_text())
        with _lock:
            for rec in data:
                mid = rec.get("id")
                if mid and mid not in _migrations:
                    # Don't restore as 'running' or 'awaiting_review' — set to failed if it was active
                    if rec.get("status") in ("running", "awaiting_review"):
                        rec["status"] = "failed"
                        rec["error"] = "Server restarted during migration"
                        rec["finished_at"] = _now_iso()
                    _migrations[mid] = rec
                    _sse_migration_subscribers.setdefault(mid, [])
        logger.info("Loaded %d migrations from history", len(data))
    except Exception as exc:
        logger.warning("Failed to load history: %s", exc)


# ---------------------------------------------------------------------------
# SSE emit helpers
# ---------------------------------------------------------------------------

def _emit_global(event: str, data: dict | str):
    """Push an SSE event to all global subscribers."""
    payload = data if isinstance(data, str) else json.dumps(data)
    msg = f"event: {event}\ndata: {payload}\n\n"
    dead = []
    for q in _sse_global_subscribers:
        try:
            q.put_nowait(msg)
        except queue.Full:
            dead.append(q)
    for q in dead:
        try:
            _sse_global_subscribers.remove(q)
        except ValueError:
            pass


def _emit_migration(mid: str, event: str, data: dict | str):
    """Push an SSE event to subscribers of a specific migration + global."""
    payload = data if isinstance(data, str) else json.dumps(data)
    msg = f"event: {event}\ndata: {payload}\n\n"

    # Per-migration subscribers
    subs = _sse_migration_subscribers.get(mid, [])
    dead = []
    for q in subs:
        try:
            q.put_nowait(msg)
        except queue.Full:
            dead.append(q)
    for q in dead:
        try:
            subs.remove(q)
        except ValueError:
            pass

    # Also push to global with migration id
    if isinstance(data, str):
        global_data = json.dumps({"migration_id": mid, "inner": data})
    else:
        gd = dict(data)
        gd["migration_id"] = mid
        global_data = json.dumps(gd)
    global_msg = f"event: {event}\ndata: {global_data}\n\n"
    dead = []
    for q in _sse_global_subscribers:
        try:
            q.put_nowait(global_msg)
        except queue.Full:
            dead.append(q)
    for q in dead:
        try:
            _sse_global_subscribers.remove(q)
        except ValueError:
            pass


# Legacy emit for backward compat (migrate.html uses /api/events)
_sse_legacy_subscribers: list[queue.Queue] = []


def _emit_legacy(event: str, data: dict | str):
    payload = data if isinstance(data, str) else json.dumps(data)
    msg = f"event: {event}\ndata: {payload}\n\n"
    dead = []
    for q in _sse_legacy_subscribers:
        try:
            q.put_nowait(msg)
        except queue.Full:
            dead.append(q)
    for q in dead:
        try:
            _sse_legacy_subscribers.remove(q)
        except ValueError:
            pass


def _emit(event: str, data: dict | str):
    """Push to legacy subscribers (backward compat)."""
    _emit_legacy(event, data)


# ---------------------------------------------------------------------------
# Per-migration helpers (log, progress, stage_done)
# ---------------------------------------------------------------------------

def _mig_log(mid: str, line: str):
    with _lock:
        rec = _migrations.get(mid)
        if rec:
            rec["log"].append(line)
            if len(rec["log"]) > MAX_LOG:
                rec["log"] = rec["log"][-MAX_LOG:]
        # legacy compat
        _migration_state["log"].append(line)
        if len(_migration_state["log"]) > MAX_LOG:
            _migration_state["log"] = _migration_state["log"][-MAX_LOG:]
    _emit_migration(mid, "log", {"message": line})
    _emit("log", {"message": line})


def _mig_set_progress(mid: str, stage: str, pct: int):
    with _lock:
        rec = _migrations.get(mid)
        if rec:
            rec["stage"] = stage
            rec["progress"] = pct
        _migration_state["stage"] = stage
        _migration_state["progress"] = pct
    _emit_migration(mid, "progress", {"stage": stage, "progress": pct})
    _emit("progress", {"stage": stage, "progress": pct})


def _mig_set_stage_done(mid: str, stage: str):
    with _lock:
        rec = _migrations.get(mid)
        if rec and stage not in rec["stages_done"]:
            rec["stages_done"].append(stage)
        if stage not in _migration_state["stages_done"]:
            _migration_state["stages_done"].append(stage)
    _emit_migration(mid, "stage_done", {"stage": stage})
    _emit("stage_done", {"stage": stage})
    _save_history()


# ---------------------------------------------------------------------------
# Per-stage report collection
# ---------------------------------------------------------------------------

def _collect_stage_report(stage_name: str, output_dir: Path) -> dict:
    """Build a summary dict for the given stage from its output files."""
    report: dict = {"stage": stage_name, "completed_at": _now_iso()}

    if stage_name == "discovery":
        audit_path = output_dir / "audit_report.json"
        if audit_path.exists():
            try:
                audit = json.loads(audit_path.read_text())
                projects = audit.get("projects", [])
                repo_details = audit.get("repo_details", {})
                cicd = audit.get("project_cicd", {})
                lfs_count = sum(1 for rd in repo_details.values() if rd.get("has_lfs"))
                ci_count = sum(1 for cd in cicd.values() if cd.get("has_ci_file"))
                gm = audit.get("group_members", {})
                unique_users = set()
                for members in gm.values():
                    for m in members:
                        unique_users.add(m.get("username", ""))
                report["summary"] = {
                    "groups": len(audit.get("groups", [])),
                    "projects": len(projects),
                    "unique_users": len(unique_users),
                    "repos_with_lfs": lfs_count,
                    "repos_with_ci": ci_count,
                }
            except Exception:
                report["summary"] = {"error": "Could not parse audit_report.json"}

    elif stage_name == "cicd":
        cicd_path = output_dir / "cicd_conversion_report.json"
        if cicd_path.exists():
            try:
                raw = json.loads(cicd_path.read_text())
                repos = raw if isinstance(raw, list) else raw.get("repos", [])
                converted = sum(1 for r in repos if r.get("status") in ("converted", "converted_with_warnings"))
                skipped = sum(1 for r in repos if r.get("status") == "skipped")
                failed = sum(1 for r in repos if r.get("status") == "failed")
                total_warnings = sum(len(r.get("warnings", [])) for r in repos)
                report["summary"] = {
                    "total_repos": len(repos),
                    "converted": converted,
                    "skipped": skipped,
                    "failed": failed,
                    "total_warnings": total_warnings,
                }
            except Exception:
                report["summary"] = {"error": "Could not parse cicd_conversion_report.json"}
        else:
            report["summary"] = {"note": "No CICD report generated (no CI files?)"}

    elif stage_name == "review_gate":
        csv_path = output_dir / "migration_review.csv"
        if csv_path.exists():
            import csv as _csv
            try:
                with open(csv_path, newline="") as f:
                    rows = list(_csv.DictReader(f))
                report["summary"] = {
                    "repos_in_review": len(rows),
                    "csv_path": str(csv_path),
                }
            except Exception:
                report["summary"] = {"repos_in_review": "?"}
        else:
            report["summary"] = {"note": "Review CSV not generated"}

    elif stage_name == "users":
        mapping_path = output_dir / "identity_mapping.json"
        if mapping_path.exists():
            try:
                mapping = json.loads(mapping_path.read_text())
                report["summary"] = {
                    "teams_created": len(mapping.get("teams_created", [])),
                    "users_mapped": len(mapping.get("user_mapping", {})),
                }
            except Exception:
                report["summary"] = {"error": "Could not parse identity_mapping.json"}
        else:
            report["summary"] = {"note": "No identity mapping generated"}

    elif stage_name == "repos":
        state_path = output_dir / "migration_state.json"
        if state_path.exists():
            try:
                state = json.loads(state_path.read_text())
                total = len(state)
                mirrored = sum(1 for v in state.values() if v.get("mirror") == "done")
                data_done = sum(1 for v in state.values() if v.get("data") == "done")
                report["summary"] = {
                    "total_repos": total,
                    "mirrored": mirrored,
                    "data_migrated": data_done,
                    "mirror_pending": total - mirrored,
                }
            except Exception:
                report["summary"] = {"error": "Could not parse migration_state.json"}
        else:
            report["summary"] = {"note": "No migration state (dry run?)"}

    elif stage_name == "validation":
        val_path = output_dir / "validation_report.json"
        if val_path.exists():
            try:
                val = json.loads(val_path.read_text())
                repo_results = val.get("repos", [])
                passed = sum(1 for r in repo_results if r.get("pass"))
                failed = len(repo_results) - passed
                workflows = val.get("workflows", [])
                w_valid = sum(1 for w in workflows if w.get("valid"))
                report["summary"] = {
                    "repos_validated": len(repo_results),
                    "passed": passed,
                    "failed": failed,
                    "workflows_validated": len(workflows),
                    "workflows_valid": w_valid,
                }
            except Exception:
                report["summary"] = {"error": "Could not parse validation_report.json"}
        else:
            report["summary"] = {"note": "No validation report generated"}

    return report


# ---------------------------------------------------------------------------
# Migration Assessment — standalone pre-migration analysis
# ---------------------------------------------------------------------------

# GitHub limits
GITHUB_MAX_FILE_SIZE_MB = 100       # hard limit for push
GITHUB_WARNING_FILE_SIZE_MB = 50    # recommended max before LFS
GITHUB_REPO_SIZE_WARNING_GB = 1     # repos >1 GB are sluggish
GITHUB_REPO_SIZE_LIMIT_GB = 5       # practical limit


def _emit_assessment(aid: str, event: str, data: dict):
    """Push an SSE event to all subscribers of a specific assessment."""
    msg = f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"
    for q in list(_assessment_sse_subscribers.get(aid, [])):
        try:
            q.put_nowait(msg)
        except queue.Full:
            pass


def _assess_log(aid: str, message: str):
    """Append a log line to an assessment record and push via SSE."""
    with _lock:
        rec = _assessments.get(aid)
        if rec:
            rec.setdefault("log", [])
            if len(rec["log"]) < MAX_LOG:
                rec["log"].append(message)
    _emit_assessment(aid, "log", {"message": message})


def _run_assessment(aid: str, body: dict):
    """Run a standalone migration assessment in a background thread."""
    gitlab_url = body.get("gitlab_url", "http://localhost:8929").rstrip("/")
    gitlab_token = body.get("gitlab_token", "")
    gitlab_group = body.get("gitlab_group", "")

    with _lock:
        rec = _assessments.get(aid)
        if rec:
            rec["status"] = "running"
            rec["started_at"] = _now_iso()

    _assess_log(aid, f"▶ Starting assessment for {gitlab_url} / {gitlab_group or '(all)'}")

    try:
        client = GitLabClient(url=gitlab_url, token=gitlab_token)

        # ── Step 1: Discover groups ──
        _assess_log(aid, "▶ Discovering groups & subgroups …")
        if gitlab_group:
            all_groups = client.list_groups()
            groups = [g for g in all_groups
                      if g.get("full_path", "").startswith(gitlab_group)
                      or g.get("path") == gitlab_group]
        else:
            groups = client.list_groups()

        for g in groups:
            g["subgroups"] = client.list_subgroups(g["id"])

        _assess_log(aid, f"  Found {len(groups)} groups")
        _emit_assessment(aid, "progress", {"step": "groups", "pct": 10})

        # ── Step 2: Discover projects ──
        _assess_log(aid, "▶ Discovering projects …")
        seen_ids: set[int] = set()
        projects: list[dict] = []
        for g in groups:
            for p in client.list_group_projects(g["id"]):
                if p["id"] not in seen_ids:
                    seen_ids.add(p["id"])
                    projects.append(p)

        _assess_log(aid, f"  Found {len(projects)} projects")
        _emit_assessment(aid, "progress", {"step": "projects", "pct": 25})

        # ── Step 3: Analyze each project ──
        _assess_log(aid, "▶ Analyzing repos for GitHub compatibility …")
        blockers: list[dict] = []
        warnings: list[dict] = []
        repo_analyses: list[dict] = []

        for i, p in enumerate(projects):
            pid = p["id"]
            pname = p.get("path_with_namespace", str(pid))
            analysis: dict = {
                "project_id": pid,
                "name": pname,
                "visibility": p.get("visibility", "private"),
                "default_branch": p.get("default_branch", "main"),
            }

            # ── Repo size (statistics API — GitLab 14+) ──
            try:
                resp = client.session.get(
                    f"{client.url}/api/v4/projects/{pid}",
                    params={"statistics": "true"},
                )
                resp.raise_for_status()
                stats = resp.json().get("statistics", {})
                repo_size_bytes = stats.get("repository_size", 0)
                repo_size_mb = repo_size_bytes / (1024 * 1024)
                analysis["repo_size_mb"] = round(repo_size_mb, 2)
                analysis["storage_size_mb"] = round(stats.get("storage_size", 0) / (1024 * 1024), 2)

                if repo_size_mb > GITHUB_REPO_SIZE_LIMIT_GB * 1024:
                    blockers.append({
                        "repo": pname,
                        "type": "repo_size_critical",
                        "detail": f"Repo is {repo_size_mb:.0f} MB — exceeds GitHub's {GITHUB_REPO_SIZE_LIMIT_GB} GB practical limit",
                        "recommendation": "Use git-filter-repo to remove large files, split the repo, or use Git LFS",
                    })
                elif repo_size_mb > GITHUB_REPO_SIZE_WARNING_GB * 1024:
                    warnings.append({
                        "repo": pname,
                        "type": "repo_size_large",
                        "detail": f"Repo is {repo_size_mb:.0f} MB — GitHub recommends < {GITHUB_REPO_SIZE_WARNING_GB} GB",
                        "recommendation": "Consider cleaning up history or using LFS for large binaries",
                    })
            except Exception:
                analysis["repo_size_mb"] = None

            # ── LFS usage ──
            has_lfs = client.has_lfs_objects(pid)
            analysis["has_lfs"] = has_lfs
            if has_lfs:
                warnings.append({
                    "repo": pname,
                    "type": "lfs_detected",
                    "detail": "Repository uses Git LFS — ensure LFS is enabled on GitHub target",
                    "recommendation": "Enable LFS on GitHub & verify LFS quota",
                })

            # ── Large files in repository tree ──
            large_files: list[dict] = []
            try:
                tree = client._paginated_get(
                    f"/api/v4/projects/{pid}/repository/tree",
                    {"recursive": "true", "per_page": 100},
                )
                for item in tree:
                    if item.get("type") == "blob":
                        # Get file size via blob API
                        try:
                            blob_resp = client.session.head(
                                f"{client.url}/api/v4/projects/{pid}/repository/blobs/{item['id']}",
                            )
                            if blob_resp.status_code == 200:
                                # Try to get size from content-length or fetch it
                                blob_detail = client.session.get(
                                    f"{client.url}/api/v4/projects/{pid}/repository/blobs/{item['id']}",
                                ).json()
                                file_size = blob_detail.get("size", 0)
                                file_size_mb = file_size / (1024 * 1024)
                                if file_size_mb > GITHUB_MAX_FILE_SIZE_MB:
                                    large_files.append({
                                        "path": item.get("path", ""),
                                        "size_mb": round(file_size_mb, 2),
                                        "severity": "blocker",
                                    })
                                    blockers.append({
                                        "repo": pname,
                                        "type": "file_too_large",
                                        "detail": f"{item.get('path', '')} is {file_size_mb:.1f} MB — exceeds GitHub's {GITHUB_MAX_FILE_SIZE_MB} MB push limit",
                                        "recommendation": "Add to .gitattributes for LFS tracking, or remove from history with git-filter-repo",
                                    })
                                elif file_size_mb > GITHUB_WARNING_FILE_SIZE_MB:
                                    large_files.append({
                                        "path": item.get("path", ""),
                                        "size_mb": round(file_size_mb, 2),
                                        "severity": "warning",
                                    })
                                    warnings.append({
                                        "repo": pname,
                                        "type": "file_large",
                                        "detail": f"{item.get('path', '')} is {file_size_mb:.1f} MB — consider LFS",
                                        "recommendation": "Track with Git LFS to avoid push slowness",
                                    })
                        except Exception:
                            pass
            except Exception as exc:
                _assess_log(aid, f"  ⚠ Could not scan tree for {pname}: {exc}")

            analysis["large_files"] = large_files

            # ── Branch & tag counts ──
            try:
                analysis["branch_count"] = len(client.list_branches(pid))
                analysis["tag_count"] = len(client.list_tags(pid))
            except Exception:
                analysis["branch_count"] = None
                analysis["tag_count"] = None

            # ── CI/CD file ──
            ci_content = client.get_file_content(pid, ".gitlab-ci.yml")
            analysis["has_ci_file"] = ci_content is not None
            if ci_content:
                try:
                    ci_parsed = yaml.safe_load(ci_content.replace('\\', '/'))
                    includes = []
                    inc = (ci_parsed or {}).get("include", [])
                    if isinstance(inc, (str, dict)):
                        includes = [inc]
                    elif isinstance(inc, list):
                        includes = inc
                    analysis["ci_includes"] = len(includes)
                    analysis["ci_stages"] = len((ci_parsed or {}).get("stages", []))
                except Exception:
                    analysis["ci_includes"] = 0
                    analysis["ci_stages"] = 0
            else:
                analysis["ci_includes"] = 0
                analysis["ci_stages"] = 0

            repo_analyses.append(analysis)

            # Progress
            pct = 25 + int((i + 1) / len(projects) * 65)
            if (i + 1) % 5 == 0 or (i + 1) == len(projects):
                _assess_log(aid, f"  Analyzed {i + 1}/{len(projects)} repos")
                _emit_assessment(aid, "progress", {"step": "analysis", "pct": pct})

        # ── Step 4: Build final assessment report ──
        _assess_log(aid, "▶ Building assessment report …")

        lfs_repos = [a for a in repo_analyses if a.get("has_lfs")]
        ci_repos = [a for a in repo_analyses if a.get("has_ci_file")]
        large_repos = [a for a in repo_analyses
                       if (a.get("repo_size_mb") or 0) > GITHUB_REPO_SIZE_WARNING_GB * 1024]

        assessment_report = {
            "id": aid,
            "gitlab_url": gitlab_url,
            "gitlab_group": gitlab_group or "(all)",
            "assessed_at": _now_iso(),
            "summary": {
                "total_groups": len(groups),
                "total_subgroups": sum(len(g.get("subgroups", [])) for g in groups),
                "total_projects": len(projects),
                "repos_with_lfs": len(lfs_repos),
                "repos_with_ci": len(ci_repos),
                "repos_large": len(large_repos),
                "total_blockers": len(blockers),
                "total_warnings": len(warnings),
            },
            "blockers": blockers,
            "warnings": warnings,
            "repos": repo_analyses,
        }

        with _lock:
            rec = _assessments.get(aid)
            if rec:
                rec["status"] = "completed"
                rec["finished_at"] = _now_iso()
                rec["report"] = assessment_report

        _assess_log(aid, f"✓ Assessment complete — {len(blockers)} blockers, {len(warnings)} warnings")
        _emit_assessment(aid, "progress", {"step": "done", "pct": 100})
        _emit_assessment(aid, "done", {"report": assessment_report})

    except requests.exceptions.ConnectionError as exc:
        _assess_log(aid, f"✗ Cannot connect to GitLab at {gitlab_url}: {exc}")
        with _lock:
            rec = _assessments.get(aid)
            if rec:
                rec["status"] = "failed"
                rec["error"] = str(exc)
                rec["finished_at"] = _now_iso()
        _emit_assessment(aid, "error", {"message": f"Connection error: {exc}"})

    except Exception as exc:
        tb = traceback.format_exc()
        _assess_log(aid, f"✗ Assessment failed: {exc}")
        logger.error(tb)
        with _lock:
            rec = _assessments.get(aid)
            if rec:
                rec["status"] = "failed"
                rec["error"] = str(exc)
                rec["finished_at"] = _now_iso()
        _emit_assessment(aid, "error", {"message": str(exc)})


# ---------------------------------------------------------------------------
# Build a MigrationConfig-like dict from form inputs
# ---------------------------------------------------------------------------

ALL_STAGES = ["discovery", "cicd", "users", "repos", "validation"]
# review_gate is auto-injected after cicd; not listed in ALL_STAGES so users don't manually select it


def _build_config(body: dict) -> dict:
    dest_type = body.get("github_dest_type", "org")  # 'org' | 'personal'
    gitlab_url = body.get("gitlab_url", "http://localhost:8929").rstrip("/")
    return {
        "gitlab": {
            "url": gitlab_url,
            "group": body.get("gitlab_group", ""),
            "token": body.get("gitlab_token", ""),
        },
        "github": {
            "org": body.get("github_org", ""),
            "token": body.get("github_token", ""),
            "dest_type": dest_type,           # 'org' or 'personal'
            "username": body.get("github_username", ""),
        },
        "user_mapping": [
            {"gitlab": body.get("gitlab_username", "root"),
             "github": body.get("github_username", "")}
        ],
        "options": {
            "dry_run": body.get("dry_run", False),
            "lfs": True,
            "concurrency": 4,
            "skip_archived": False,
            "repo_limit": int(body["repo_limit"]) if body.get("repo_limit") else None,
        },
        "output_dir": _DEFAULT_OUTPUT_DIR,  # overridden per-migration in _run_migration
    }


class _DictConfig:
    """Minimal MigrationConfig work-alike backed by a plain dict."""
    def __init__(self, data: dict):
        self.data = data
    def get(self, key, default=None):
        return self.data.get(key, default)
    def __getitem__(self, key):
        return self.data[key]
    def __contains__(self, key):
        return key in self.data


# ---------------------------------------------------------------------------
# Migration runner (runs in a background thread)
# ---------------------------------------------------------------------------

def _run_migration(mid: str, body: dict):
    cfg_dict = _build_config(body)
    cfg = _DictConfig(cfg_dict)

    # Determine which stages to run (from UI checkboxes)
    requested_stages = body.get("stages", ALL_STAGES)
    if not requested_stages:
        requested_stages = ALL_STAGES
    # Validate stage names
    requested_stages = [s for s in requested_stages if s in ALL_STAGES]

    with _lock:
        rec = _migrations.get(mid)
        if rec:
            rec["status"] = "running"
            rec["started_at"] = _now_iso()
            rec["stages_requested"] = requested_stages
            rec["config"] = cfg_dict

        # Legacy compat
        _migration_state["running"] = True
        _migration_state["stage"] = None
        _migration_state["progress"] = 0
        _migration_state["stages_done"] = []
        _migration_state["stages_skipped"] = []
        _migration_state["stages_total"] = requested_stages
        _migration_state["log"] = []
        _migration_state["error"] = None
        _migration_state["config"] = cfg_dict
        _migration_state["migrated_repos"] = []
        _migration_state["migrated_teams"] = []

    _emit_global("migration_started", {"id": mid})
    _save_history()

    # Each migration gets its own output directory to avoid collisions
    output_dir = Path(cfg_dict["output_dir"]) / mid
    cfg_dict["output_dir"] = str(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Create a resume event for this migration (reuse if already present)
    resume_event = _resume_events.get(mid) or threading.Event()
    _resume_events[mid] = resume_event

    # Create a stop event for this migration (reuse if already present)
    stop_event = _stop_events.get(mid) or threading.Event()
    _stop_events[mid] = stop_event

    all_stage_defs = [
        ("discovery",    DiscoveryStage),
        ("cicd",         CICDMigrationStage),
        ("review_gate",  ReviewGateStage),      # auto-injected after cicd
        ("users",        UserMigrationStage),
        ("repos",        RepoMigrationStage),
        ("validation",   ValidationStage),
    ]

    # Filter to only requested stages, preserving order
    # review_gate is auto-included after cicd so humans review before pushing
    auto_review = any(s in requested_stages for s in ("cicd", "discovery"))
    stages = []
    for n, c in all_stage_defs:
        if n == "review_gate":
            if auto_review:
                stages.append((n, c))
            continue
        if n in requested_stages:
            stages.append((n, c))

    # Update stages_requested to include auto-injected stages
    actual_stage_names = [s[0] for s in stages]
    with _lock:
        if rec:
            rec["stages_requested"] = actual_stage_names
        _migration_state["stages_total"] = actual_stage_names

    skipped = [n for n, _ in all_stage_defs if n not in actual_stage_names]

    # Emit skipped stages so UI can mark them
    for s in skipped:
        _emit_migration(mid, "stage_skipped", {"stage": s})
        _emit("stage_skipped", {"stage": s})
        with _lock:
            if rec:
                rec["stages_skipped"].append(s)
            _migration_state["stages_skipped"].append(s)

    dest_type = cfg_dict.get("github", {}).get("dest_type", "org")
    _mig_log(mid, f"▶ GitHub destination: {dest_type}")
    _mig_log(mid, f"▶ Stages to run: {', '.join(s[0] for s in stages)} | Skipped: {', '.join(skipped) or 'none'}")

    total = len(stages)

    try:
        for idx, (name, cls) in enumerate(stages):
            # ── CHECK STOP before each stage ──
            if stop_event.is_set():
                _mig_log(mid, "⏹ Migration stopped by user")
                with _lock:
                    if rec and rec.get("status") != "cancelled":
                        rec["status"] = "cancelled"
                        rec["finished_at"] = _now_iso()
                    _migration_state["running"] = False
                return

            base_pct = int((idx / total) * 100)
            _mig_set_progress(mid, name, base_pct)
            _mig_log(mid, f"▶ Starting stage: {name}")

            stage_obj = cls(cfg)
            ok = stage_obj.execute()

            # ── CHECK STOP after stage completes ──
            if stop_event.is_set():
                _mig_log(mid, f"⏹ Migration stopped after stage '{name}'")
                with _lock:
                    if rec and rec.get("status") != "cancelled":
                        rec["status"] = "cancelled"
                        rec["finished_at"] = _now_iso()
                    _migration_state["running"] = False
                return

            if not ok:
                _mig_log(mid, f"✗ Stage {name} failed")
                with _lock:
                    if rec:
                        rec["error"] = f"Stage '{name}' failed"
                        rec["status"] = "failed"
                        rec["finished_at"] = _now_iso()
                    _migration_state["error"] = f"Stage '{name}' failed"
                    _migration_state["running"] = False
                _emit_migration(mid, "error", {"stage": name, "message": f"Stage '{name}' failed"})
                _emit("error", {"stage": name, "message": f"Stage '{name}' failed"})
                _emit_global("migration_finished", {"id": mid, "status": "failed"})
                _save_history()
                return

            _mig_set_stage_done(mid, name)
            done_pct = int(((idx + 1) / total) * 100)
            _mig_set_progress(mid, name, done_pct)
            _mig_log(mid, f"✓ Stage {name} complete ({done_pct}%)")

            # ── Collect per-stage report ──
            stage_report = _collect_stage_report(name, output_dir)
            with _lock:
                if rec:
                    rec.setdefault("stage_reports", {})[name] = stage_report
            summary = stage_report.get("summary", {})
            if summary:
                _mig_log(mid, f"📋 {name} report: {json.dumps(summary, default=str)}")
            _emit_migration(mid, "stage_report", {"stage": name, "report": stage_report})
            _save_history()

            # After discovery, capture repo list for rollback tracking
            # and apply repo_limit if set (trim audit_report.json)
            if name == "discovery":
                audit_path = output_dir / "audit_report.json"
                if audit_path.exists():
                    audit = json.loads(audit_path.read_text())

                    # ── repo_limit: trim projects for safe testing ──
                    repo_limit = cfg_dict.get("options", {}).get("repo_limit")
                    all_projects = audit.get("projects", [])
                    if repo_limit and repo_limit > 0 and len(all_projects) > repo_limit:
                        _mig_log(mid, f"⚙ repo_limit={repo_limit} — trimming {len(all_projects)} projects to first {repo_limit}")
                        audit["projects"] = all_projects[:repo_limit]
                        # Rewrite the audit so downstream stages see the trimmed list
                        audit_path.write_text(json.dumps(audit, indent=2, default=str))

                    from migration_framework.stages.repo_migration import _github_repo_name
                    repos = [_github_repo_name(p) for p in audit.get("projects", [])]
                    teams = [g.get("full_path", g["path"]).replace("/", "-").lower()
                             for g in audit.get("groups", [])]
                    with _lock:
                        if rec:
                            rec["migrated_repos"] = repos
                            rec["migrated_teams"] = teams
                        _migration_state["migrated_repos"] = repos
                        _migration_state["migrated_teams"] = teams

            # ──────────────────────────────────────────────────────────
            # PAUSE after review_gate — wait for human to click Resume
            # ──────────────────────────────────────────────────────────
            if name == "review_gate":
                csv_path = output_dir / "migration_review.csv"
                _mig_log(mid, f"⏸ Migration paused — review CSV at: {csv_path}")
                _mig_log(mid, "⏸ Download the CSV, review each repo, then click Resume in the dashboard")
                with _lock:
                    if rec:
                        rec["status"] = "awaiting_review"
                        rec["review_csv_path"] = str(csv_path)
                _emit_migration(mid, "awaiting_review", {
                    "message": "Review CSV generated — migration paused for human validation",
                    "csv_path": str(csv_path),
                })
                _emit_global("migration_paused", {"id": mid, "status": "awaiting_review"})
                _save_history()

                # Block until resume signal OR stop signal
                logger.info("[Migration %s] Waiting for human review …", mid)
                while not resume_event.is_set():
                    if stop_event.is_set():
                        _mig_log(mid, "⏹ Migration stopped during review")
                        with _lock:
                            if rec and rec.get("status") != "cancelled":
                                rec["status"] = "cancelled"
                                rec["finished_at"] = _now_iso()
                            _migration_state["running"] = False
                        return
                    resume_event.wait(timeout=0.5)  # poll every 500ms
                logger.info("[Migration %s] Resumed by human", mid)

                _mig_log(mid, "▶ Migration resumed after human review")
                with _lock:
                    if rec:
                        rec["status"] = "running"
                _emit_migration(mid, "resumed", {"message": "Migration resumed"})
                _emit_global("migration_resumed", {"id": mid, "status": "running"})
                _save_history()

        # Don't mark completed if already cancelled by stop
        if not stop_event.is_set():
            _mig_log(mid, "✓ All stages complete!")
            with _lock:
                if rec:
                    rec["status"] = "completed"
                    rec["progress"] = 100
                    rec["finished_at"] = _now_iso()
            _emit_migration(mid, "done", {"message": "Migration finished successfully"})
            _emit("done", {"message": "Migration finished successfully"})
            _emit_global("migration_finished", {"id": mid, "status": "completed"})

    except Exception as exc:
        # Don't overwrite cancelled status with failed
        if stop_event.is_set():
            logger.info("[Migration %s] Exception during stop (expected): %s", mid, exc)
            return
        tb = traceback.format_exc()
        _mig_log(mid, f"✗ Exception: {exc}")
        logger.error(tb)
        with _lock:
            if rec:
                rec["error"] = str(exc)
                rec["status"] = "failed"
                rec["finished_at"] = _now_iso()
            _migration_state["error"] = str(exc)
        _emit_migration(mid, "error", {"stage": (rec or {}).get("stage"), "message": str(exc)})
        _emit("error", {"stage": _migration_state.get("stage"), "message": str(exc)})
        _emit_global("migration_finished", {"id": mid, "status": "failed"})
    finally:
        with _lock:
            _migration_state["running"] = False
        _resume_events.pop(mid, None)
        _stop_events.pop(mid, None)
        _save_history()


# ---------------------------------------------------------------------------
# Rollback runner (runs in a background thread)
# ---------------------------------------------------------------------------

def _run_rollback(mid: str, body: dict):
    with _lock:
        rec = _migrations.get(mid)
        if rec:
            rec["status"] = "running"
            rec["started_at"] = _now_iso()
            rec["stage"] = "rollback"

        _migration_state["running"] = True
        _migration_state["stage"] = "rollback"
        _migration_state["progress"] = 0
        _migration_state["error"] = None
        cfg_dict = _migration_state.get("config")
        repos = list(_migration_state.get("migrated_repos", []))
        teams = list(_migration_state.get("migrated_teams", []))

    _emit_global("migration_started", {"id": mid})
    _save_history()

    # Allow override from body
    gh_org = body.get("github_org", "") or (cfg_dict or {}).get("github", {}).get("org", "")
    gh_token = body.get("github_token", "") or (cfg_dict or {}).get("github", {}).get("token", "")
    dest_type = body.get("github_dest_type", "") or (cfg_dict or {}).get("github", {}).get("dest_type", "org")
    gh_username = body.get("github_username", "") or (cfg_dict or {}).get("github", {}).get("username", "")

    # For personal accounts, the "owner" is the username
    gh_owner = gh_username if dest_type == "personal" else gh_org

    if not gh_owner or not gh_token:
        _mig_log(mid, "✗ Rollback failed: missing GitHub owner/token")
        with _lock:
            if rec:
                rec["status"] = "failed"
                rec["error"] = "Missing GitHub credentials for rollback"
                rec["finished_at"] = _now_iso()
            _migration_state["running"] = False
            _migration_state["error"] = "Missing GitHub credentials for rollback"
        _emit("error", {"stage": "rollback", "message": "Missing GitHub credentials"})
        _emit_global("migration_finished", {"id": mid, "status": "failed"})
        _save_history()
        return

    session = requests.Session()
    session.headers.update({
        "Authorization": f"token {gh_token}",
        "Accept": "application/vnd.github+json",
    })

    total_items = len(repos) + len(teams)
    done = 0

    _mig_log(mid, f"▶ Rollback: deleting {len(repos)} repos and {len(teams)} teams from {gh_owner} ({dest_type})")

    try:
        # Delete repos
        for repo in repos:
            _mig_log(mid, f"  Deleting repo {gh_owner}/{repo} …")
            resp = session.delete(f"https://api.github.com/repos/{gh_owner}/{repo}")
            if resp.status_code in (204, 404):
                _mig_log(mid, f"  ✓ {repo} deleted" if resp.status_code == 204 else f"  ⊘ {repo} not found (already gone)")
            else:
                _mig_log(mid, f"  ✗ {repo} delete failed: {resp.status_code} {resp.text[:200]}")
            done += 1
            pct = int((done / max(total_items, 1)) * 100)
            _mig_set_progress(mid, "rollback", pct)

        # Delete teams (org mode only — personal accounts don't have teams)
        if dest_type == "org":
            for team_slug in teams:
                _mig_log(mid, f"  Deleting team {team_slug} …")
                resp = session.delete(f"https://api.github.com/orgs/{gh_org}/teams/{team_slug}")
                if resp.status_code in (204, 404):
                    _mig_log(mid, f"  ✓ {team_slug} deleted" if resp.status_code == 204 else f"  ⊘ {team_slug} not found")
                else:
                    _mig_log(mid, f"  ✗ {team_slug} delete failed: {resp.status_code} {resp.text[:200]}")
                done += 1
                pct = int((done / max(total_items, 1)) * 100)
                _mig_set_progress(mid, "rollback", pct)
        else:
            _mig_log(mid, "  ▷ Skipping team deletion (personal account)")

        # Clean output dir
        output_dir = Path((cfg_dict or {}).get("output_dir", _DEFAULT_OUTPUT_DIR))
        if output_dir.exists():
            import shutil
            shutil.rmtree(output_dir, ignore_errors=True)
            _mig_log(mid, f"  ✓ Cleaned output directory {output_dir}")

        with _lock:
            if rec:
                rec["status"] = "completed"
                rec["progress"] = 100
                rec["finished_at"] = _now_iso()
            _migration_state["migrated_repos"] = []
            _migration_state["migrated_teams"] = []
            _migration_state["stages_done"] = []

        _mig_log(mid, "✓ Rollback complete!")
        _emit("done", {"message": "Rollback finished"})
        _emit_global("migration_finished", {"id": mid, "status": "completed"})

    except Exception as exc:
        _mig_log(mid, f"✗ Rollback exception: {exc}")
        with _lock:
            if rec:
                rec["error"] = str(exc)
                rec["status"] = "failed"
                rec["finished_at"] = _now_iso()
            _migration_state["error"] = str(exc)
        _emit("error", {"stage": "rollback", "message": str(exc)})
        _emit_global("migration_finished", {"id": mid, "status": "failed"})
    finally:
        with _lock:
            _migration_state["running"] = False
        _save_history()


# ---------------------------------------------------------------------------
# HTTP request handler
# ---------------------------------------------------------------------------

class MigrationAPIHandler(http.server.BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        logger.debug(fmt, *args)

    # ----- helpers -----

    def _send_json(self, data: dict | list, status: int = 200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw)

    # ----- CORS preflight -----

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    # ----- routes -----

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path == "/health":
            self._send_json({"ok": True})

        elif path == "/api/status":
            # Legacy endpoint for backward compat (migrate.html)
            with _lock:
                snap = dict(_migration_state)
                snap.pop("config", None)
            self._send_json(snap)

        elif path == "/api/events":
            # Legacy SSE endpoint (migrate.html)
            self._handle_sse_legacy()

        elif path == "/api/migrations":
            self._handle_list_migrations()

        elif path.startswith("/api/migrations/"):
            parts = path.split("/")
            # /api/migrations/<id>
            if len(parts) == 4:
                self._handle_get_migration(parts[3])
            # /api/migrations/<id>/events
            elif len(parts) == 5 and parts[4] == "events":
                self._handle_sse_migration(parts[3])
            # /api/migrations/<id>/review-csv
            elif len(parts) == 5 and parts[4] == "review-csv":
                self._handle_review_csv(parts[3])
            # /api/migrations/<id>/review-csv-json  (CSV as JSON for table rendering)
            elif len(parts) == 5 and parts[4] == "review-csv-json":
                self._handle_csv_as_json(parts[3], "migration_review.csv")
            # /api/migrations/<id>/final-report  (validation + cicd as JSON table)
            elif len(parts) == 5 and parts[4] == "final-report":
                self._handle_final_report(parts[3])
            # /api/migrations/<id>/stage-reports  (per-stage summary reports)
            elif len(parts) == 5 and parts[4] == "stage-reports":
                self._handle_stage_reports(parts[3])
            else:
                self._send_json({"error": "not found"}, 404)

        elif path == "/api/dashboard/events":
            self._handle_sse_global()

        # ── Assessment endpoints ──
        elif path == "/api/assessments":
            self._handle_list_assessments()

        elif path.startswith("/api/assessments/"):
            parts = path.split("/")
            if len(parts) == 4:
                self._handle_get_assessment(parts[3])
            elif len(parts) == 5 and parts[4] == "events":
                self._handle_sse_assessment(parts[3])
            else:
                self._send_json({"error": "not found"}, 404)

        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path == "/api/migrate":
            self._handle_migrate()
        elif path == "/api/rollback":
            self._handle_rollback()
        elif path.startswith("/api/migrations/"):
            parts = path.split("/")
            # POST /api/migrations/<id>/resume
            if len(parts) == 5 and parts[4] == "resume":
                self._handle_resume(parts[3])
            # POST /api/migrations/<id>/stop
            elif len(parts) == 5 and parts[4] == "stop":
                self._handle_stop(parts[3])
            # POST /api/migrations/<id>/upload-csv
            elif len(parts) == 5 and parts[4] == "upload-csv":
                self._handle_upload_csv(parts[3])
            else:
                self._send_json({"error": "not found"}, 404)
        elif path == "/api/assess":
            self._handle_assess()
        else:
            self._send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")

        # DELETE /api/migrations/<id> — remove from history
        if path.startswith("/api/migrations/"):
            parts = path.split("/")
            if len(parts) == 4:
                mid = parts[3]
                with _lock:
                    rec = _migrations.get(mid)
                    if not rec:
                        self._send_json({"error": "not found"}, 404)
                        return
                    if rec.get("status") in ("running", "awaiting_review"):
                        self._send_json({"error": "Cannot delete an active migration — stop it first"}, 409)
                        return
                    del _migrations[mid]
                    _sse_migration_subscribers.pop(mid, None)
                _save_history()
                _emit_global("migration_deleted", {"id": mid})
                self._send_json({"ok": True, "message": f"Migration {mid} deleted"})
            else:
                self._send_json({"error": "not found"}, 404)
        else:
            self._send_json({"error": "not found"}, 404)

    # ----- SSE streams -----

    def _handle_sse_legacy(self):
        """Legacy SSE stream for migrate.html backward compat."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q: queue.Queue = queue.Queue(maxsize=200)
        _sse_legacy_subscribers.append(q)

        # Send current state as initial snapshot
        with _lock:
            snap = dict(_migration_state)
            snap.pop("config", None)
        self.wfile.write(f"event: snapshot\ndata: {json.dumps(snap)}\n\n".encode())
        self.wfile.flush()

        try:
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(msg.encode())
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                _sse_legacy_subscribers.remove(q)
            except ValueError:
                pass

    def _handle_sse_global(self):
        """Global SSE stream for the dashboard — all migration events."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q: queue.Queue = queue.Queue(maxsize=500)
        _sse_global_subscribers.append(q)

        # Send full snapshot of all migrations
        with _lock:
            all_recs = [_safe_record(r) for r in _migrations.values()]
        self.wfile.write(f"event: snapshot\ndata: {json.dumps(all_recs)}\n\n".encode())
        self.wfile.flush()

        try:
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(msg.encode())
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                _sse_global_subscribers.remove(q)
            except ValueError:
                pass

    def _handle_sse_migration(self, mid: str):
        """SSE stream for a single migration."""
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return
            subs = _sse_migration_subscribers.setdefault(mid, [])

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q: queue.Queue = queue.Queue(maxsize=200)
        subs.append(q)

        # Send current record as snapshot
        with _lock:
            snap = _safe_record(rec)
        self.wfile.write(f"event: snapshot\ndata: {json.dumps(snap)}\n\n".encode())
        self.wfile.flush()

        try:
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(msg.encode())
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                subs.remove(q)
            except ValueError:
                pass

    # ----- list / get migrations -----

    def _handle_list_migrations(self):
        with _lock:
            recs = [_safe_record(r) for r in _migrations.values()]
        # Sort: running first, then by created_at descending
        status_order = {"running": 0, "awaiting_review": 1, "queued": 2, "failed": 3, "completed": 4, "cancelled": 5}
        recs.sort(key=lambda r: (status_order.get(r.get("status", ""), 9), r.get("created_at", "")),
                  reverse=False)
        # Re-sort: running first, then newest first within each status group
        recs.sort(key=lambda r: (status_order.get(r.get("status", ""), 9),
                                 "" if r.get("status") == "running" else r.get("created_at", "")))
        self._send_json(recs)

    def _handle_get_migration(self, mid: str):
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return
            self._send_json(_safe_record(rec))

    # ----- review-csv download -----

    def _handle_review_csv(self, mid: str):
        """Serve the migration_review.csv for download."""
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return
            csv_path = rec.get("review_csv_path", "")

        if not csv_path:
            # Try default location
            cfg = rec.get("config", {})
            output_dir = cfg.get("output_dir", os.path.join(_DEFAULT_OUTPUT_DIR, mid))
            csv_path = str(Path(output_dir) / "migration_review.csv")

        csv_file = Path(csv_path)
        if not csv_file.exists():
            self._send_json({"error": "Review CSV not yet generated"}, 404)
            return

        body = csv_file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Disposition", f'attachment; filename="migration_review_{mid}.csv"')
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ----- CSV as JSON (for dashboard table rendering) -----

    def _handle_csv_as_json(self, mid: str, csv_filename: str):
        """Return a CSV file's contents as a JSON array of objects for table rendering."""
        import csv as _csv
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return

        cfg = rec.get("config", {})
        output_dir = cfg.get("output_dir", os.path.join(_DEFAULT_OUTPUT_DIR, mid))

        # Check for updated CSV first, then original
        updated_path = Path(output_dir) / csv_filename.replace(".csv", "_updated.csv")
        original_path = Path(output_dir) / csv_filename
        csv_path = updated_path if updated_path.exists() else original_path

        if not csv_path.exists():
            self._send_json({"error": "CSV not yet generated"}, 404)
            return

        rows = []
        with open(csv_path, newline="") as f:
            reader = _csv.DictReader(f)
            for row in reader:
                rows.append(dict(row))

        self._send_json({"columns": list(rows[0].keys()) if rows else [], "rows": rows})

    # ----- per-stage reports -----

    def _handle_stage_reports(self, mid: str):
        """Return per-stage summary reports for a migration."""
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return
            reports = dict(rec.get("stage_reports", {}))
        self._send_json({"id": mid, "stage_reports": reports})

    # ----- final report (aggregated JSON) -----

    def _handle_final_report(self, mid: str):
        """Return aggregated final validation report as JSON for dashboard table."""
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return

        cfg = rec.get("config", {})
        output_dir = Path(cfg.get("output_dir", os.path.join(_DEFAULT_OUTPUT_DIR, mid)))

        # Load validation report
        val_path = output_dir / "validation_report.json"
        val_data = {}
        if val_path.exists():
            try:
                val_data = json.loads(val_path.read_text())
            except Exception:
                pass

        # Load CICD report
        cicd_path = output_dir / "cicd_conversion_report.json"
        cicd_data = []
        if cicd_path.exists():
            try:
                raw = json.loads(cicd_path.read_text())
                cicd_data = raw if isinstance(raw, list) else raw.get("repos", [])
            except Exception:
                pass

        # Index by repo name
        cicd_by_repo = {e.get("repo", ""): e for e in cicd_data}
        val_by_repo = {e.get("repo", ""): e for e in val_data.get("repos", [])}

        # Build merged rows
        migrated = rec.get("migrated_repos", [])
        all_repos = sorted(set(migrated) | set(cicd_by_repo.keys()) | set(val_by_repo.keys()))

        rows = []
        for repo in all_repos:
            cr = cicd_by_repo.get(repo, {})
            vr = val_by_repo.get(repo, {})
            checks = vr.get("checks", {})
            rows.append({
                "repo": repo,
                "mirrored": repo in migrated,
                "cicd_status": cr.get("status", "-"),
                "cicd_warnings": len(cr.get("warnings", [])),
                "validation_pass": vr.get("pass", "-"),
                "branches_match": checks.get("branches", {}).get("match", "-"),
                "tags_match": checks.get("tags", {}).get("match", "-"),
                "head_sha_match": checks.get("head_sha", {}).get("match", "-"),
                "gl_branches": checks.get("branches", {}).get("gitlab", "-"),
                "gh_branches": checks.get("branches", {}).get("github", "-"),
            })

        columns = ["repo", "mirrored", "cicd_status", "cicd_warnings",
                   "validation_pass", "branches_match", "tags_match",
                   "head_sha_match", "gl_branches", "gh_branches"]
        self._send_json({"columns": columns, "rows": rows, "summary": {
            "total": len(rows),
            "mirrored": sum(1 for r in rows if r["mirrored"]),
            "cicd_ok": sum(1 for r in rows if r["cicd_status"] in ("converted", "converted_with_warnings")),
            "validation_pass": sum(1 for r in rows if r["validation_pass"] is True),
        }})

    # ----- upload reviewed CSV -----

    def _handle_upload_csv(self, mid: str):
        """Accept an uploaded (edited) review CSV and store it alongside the original."""
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return
            if rec.get("status") != "awaiting_review":
                self._send_json({
                    "error": f"Upload only allowed during awaiting_review (status={rec.get('status')})"
                }, 409)
                return

        # Read the request body
        content_length = int(self.headers.get("Content-Length", 0))
        if content_length == 0:
            self._send_json({"error": "Empty body — attach CSV file content"}, 400)
            return

        body = self.rfile.read(content_length)

        # Determine output directory
        cfg = rec.get("config", {})
        output_dir = Path(cfg.get("output_dir", os.path.join(_DEFAULT_OUTPUT_DIR, mid)))
        output_dir.mkdir(parents=True, exist_ok=True)

        # Save as migration_review_updated.csv
        updated_path = output_dir / "migration_review_updated.csv"
        updated_path.write_bytes(body)

        # Also store path in record
        with _lock:
            if rec:
                rec["review_csv_updated_path"] = str(updated_path)
        _save_history()

        _mig_log(mid, f"\u2713 Updated review CSV uploaded ({len(body)} bytes)")
        _emit_migration(mid, "csv_uploaded", {"message": "Updated CSV uploaded", "path": str(updated_path)})

        logger.info("[Migration %s] Updated review CSV saved to %s (%d bytes)", mid, updated_path, len(body))
        self._send_json({"ok": True, "message": "Review CSV uploaded", "path": str(updated_path)})

    # ----- resume -----

    def _handle_resume(self, mid: str):
        """Resume a migration that is awaiting human review."""
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return
            if rec.get("status") != "awaiting_review":
                self._send_json({
                    "error": f"Migration is not awaiting review (status={rec.get('status')})"
                }, 409)
                return

        evt = _resume_events.get(mid)
        if not evt:
            self._send_json({"error": "No resume event found — migration may have already finished"}, 409)
            return

        evt.set()  # unblock the migration thread
        self._send_json({"ok": True, "message": f"Migration {mid} resumed"})

    # ----- stop -----

    def _handle_stop(self, mid: str):
        """Stop a running or awaiting_review migration."""
        with _lock:
            rec = _migrations.get(mid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return
            status = rec.get("status")
            if status not in ("running", "awaiting_review"):
                self._send_json({
                    "error": f"Migration is not stoppable (status={status})"
                }, 409)
                return

        evt = _stop_events.get(mid)
        if not evt:
            self._send_json({"error": "No stop event found — migration may have already finished"}, 409)
            return

        evt.set()  # signal the migration thread to stop

        # Immediately mark as cancelled so the UI updates right away
        with _lock:
            rec = _migrations.get(mid)
            if rec:
                rec["status"] = "cancelled"
                rec["finished_at"] = _now_iso()
            _migration_state["running"] = False
        _mig_log(mid, "⏹ Migration stopped by user")
        _emit_migration(mid, "stopped", {"message": "Migration stopped by user"})
        _emit_global("migration_finished", {"id": mid, "status": "cancelled"})
        _save_history()
        self._send_json({"ok": True, "message": f"Migration {mid} stopped"})

    # ----- migrate -----

    def _handle_migrate(self):
        body = self._read_body()

        # basic validation — in dry-run mode, only GitLab token is needed
        if body.get("dry_run"):
            required = ["gitlab_token"]
        else:
            dest_type = body.get("github_dest_type", "org")
            if dest_type == "personal":
                required = ["gitlab_token", "github_token", "github_username"]
            else:
                required = ["gitlab_token", "github_token", "github_org"]
        missing = [k for k in required if not body.get(k)]
        if missing:
            self._send_json({"error": f"Missing fields: {', '.join(missing)}"}, 400)
            return

        # Validate stages if provided
        requested_stages = body.get("stages", [])
        if requested_stages and not any(s in ALL_STAGES for s in requested_stages):
            self._send_json({"error": "No valid stages selected"}, 400)
            return

        # Register the migration
        record = _new_migration(body)
        mid = record["id"]

        t = threading.Thread(target=_run_migration, args=(mid, body), daemon=True)
        t.start()
        self._send_json({"ok": True, "message": "Migration started", "migration_id": mid})

    # ----- rollback -----

    def _handle_rollback(self):
        with _lock:
            if _migration_state["running"]:
                self._send_json({"error": "Operation already running"}, 409)
                return

        body = self._read_body()

        # Register rollback as a migration with type info
        body.setdefault("stages", ["rollback"])
        body.setdefault("gitlab_url", "rollback")
        body.setdefault("gitlab_group", "rollback")
        record = _new_migration(body)
        mid = record["id"]
        with _lock:
            record["source"] = "rollback"
            record["source_group"] = "rollback"

        t = threading.Thread(target=_run_rollback, args=(mid, body), daemon=True)
        t.start()
        self._send_json({"ok": True, "message": "Rollback started", "migration_id": mid})

    # ----- assessment handlers -----

    def _handle_assess(self):
        """POST /api/assess — start a standalone migration assessment."""
        body = self._read_body()

        # Validate required fields
        if not body.get("gitlab_url") or not body.get("gitlab_token"):
            self._send_json({"error": "Missing required fields: gitlab_url, gitlab_token"}, 400)
            return

        aid = str(uuid.uuid4())[:8]
        record = {
            "id": aid,
            "status": "queued",
            "gitlab_url": body.get("gitlab_url", "").rstrip("/"),
            "gitlab_group": body.get("gitlab_group", ""),
            "created_at": _now_iso(),
            "started_at": None,
            "finished_at": None,
            "log": [],
            "error": None,
            "report": None,
        }
        with _lock:
            _assessments[aid] = record
            _assessment_sse_subscribers[aid] = []

        t = threading.Thread(target=_run_assessment, args=(aid, body), daemon=True)
        t.start()
        self._send_json({"ok": True, "message": "Assessment started", "assessment_id": aid})

    def _handle_list_assessments(self):
        """GET /api/assessments — list all assessments."""
        with _lock:
            items = []
            for rec in _assessments.values():
                safe = dict(rec)
                # Don't send full report in list view — too large
                if safe.get("report"):
                    safe["report_summary"] = safe["report"].get("summary", {})
                    safe.pop("report", None)
                safe.pop("log", None)  # omit log from list
                items.append(safe)
        self._send_json(sorted(items, key=lambda x: x.get("created_at", ""), reverse=True))

    def _handle_get_assessment(self, aid: str):
        """GET /api/assessments/<id> — full assessment detail."""
        with _lock:
            rec = _assessments.get(aid)
            if not rec:
                self._send_json({"error": "not found"}, 404)
                return
            self._send_json(dict(rec))

    def _handle_sse_assessment(self, aid: str):
        """GET /api/assessments/<id>/events — SSE stream for an assessment."""
        with _lock:
            if aid not in _assessments:
                self._send_json({"error": "not found"}, 404)
                return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q: queue.Queue = queue.Queue(maxsize=200)
        with _lock:
            _assessment_sse_subscribers.setdefault(aid, []).append(q)

        # Send current state as snapshot
        with _lock:
            rec = _assessments.get(aid, {})
            snap = {
                "id": aid,
                "status": rec.get("status"),
                "log": rec.get("log", []),
            }
        self.wfile.write(f"event: snapshot\ndata: {json.dumps(snap)}\n\n".encode())
        self.wfile.flush()

        try:
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(msg.encode())
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    # Stop streaming once assessment is done
                    with _lock:
                        rec = _assessments.get(aid, {})
                        if rec.get("status") in ("completed", "failed"):
                            break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                _assessment_sse_subscribers.get(aid, []).remove(q)
            except ValueError:
                pass


# ---------------------------------------------------------------------------
# Threaded TCP server (reuse address to avoid port-in-use on restart)
# ---------------------------------------------------------------------------

class _ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve(host: str = "0.0.0.0", port: int = 5555):
    _load_history()
    server = _ThreadedServer((host, port), MigrationAPIHandler)
    logger.info("Migration API listening on %s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down …")
        server.shutdown()


if __name__ == "__main__":
    serve()
