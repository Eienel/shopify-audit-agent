"""
Web dashboard for the Shopify Audit & Outreach Agent.
--------------------------------------------------------------------
A small Flask app, private by default. It runs the same pipeline as the
CLI, but streams progress to a browser and shows, per store:

  - the specific problems found on THAT store (evidence, cost, fix)
  - whether the top finding survived an independent re-check
  - the unique email drafted for that store, quoting its own problems
  - Approve / Skip buttons, so nothing is ever "ready to send" without
    a human decision

Run it:
    export COASTY_API_KEY="sk-coasty-live-..."
    export APP_ACCESS_KEY="your-long-random-password"
    python3 app.py

Then open http://127.0.0.1:5000 and sign in with APP_ACCESS_KEY.
See access.py for issuing additional (or paid) keys.
"""

from __future__ import annotations

import os
import secrets
import threading
from datetime import datetime, timezone
from functools import wraps

from flask import (Flask, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

import access
from shopify_audit_agent import (CoastyError, DAILY_TARGET, REPORT_FILE,
                                 SEEN_STORES_FILE, load_seen_stores,
                                 run_pipeline, write_report)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("APP_SECRET_KEY") or secrets.token_hex(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.environ.get("APP_HTTPS_ONLY", "").lower() in ("1", "true", "yes"):
    app.config["SESSION_COOKIE_SECURE"] = True

MAX_TARGET = 25

# ---------------------------------------------------------------------
# Run state (single run at a time, held in memory)
# ---------------------------------------------------------------------

STATE_LOCK = threading.Lock()
STATE: dict = {
    "status": "idle",          # idle | running | done | error
    "phase": "",
    "started_at": None,
    "finished_at": None,
    "target": DAILY_TARGET,
    "log": [],
    "stores": [],
    "error": None,
    "run_tag": None,
    "total_tasks": 0,
    "total_steps": 0,
    "report_path": None,
    "started_by": None,
}


def _reset_state(target: int, who: str):
    with STATE_LOCK:
        STATE.update({
            "status": "running",
            "phase": "discovering",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None,
            "target": target,
            "log": [],
            "stores": [],
            "error": None,
            "run_tag": None,
            "total_tasks": 0,
            "total_steps": 0,
            "report_path": None,
            "started_by": who,
        })


def _log(line: str):
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    with STATE_LOCK:
        STATE["log"].append(f"[{stamp}] {line}")
        # Keep the log bounded so a long run cannot grow without limit.
        if len(STATE["log"]) > 800:
            del STATE["log"][:-800]
        lowered = line.lower()
        if "discovering" in lowered:
            STATE["phase"] = "discovering"
        elif lowered.startswith("=== auditing"):
            STATE["phase"] = "auditing"
        elif lowered.startswith("=== verifying"):
            STATE["phase"] = "verifying"
        elif lowered.startswith("=== drafting"):
            STATE["phase"] = "drafting"
        elif "ranked results" in lowered:
            STATE["phase"] = "ranking"
    print(line, flush=True)


def _public_store(store: dict) -> dict:
    """The shape the browser needs -- no raw agent transcripts."""
    verification = store.get("verification") or {}
    outreach = store.get("outreach") or {}
    return {
        "id": store.get("id"),
        "rank": store.get("rank"),
        "url": store.get("url"),
        "store_name": store.get("store_name"),
        "contact_email": store.get("contact_email"),
        "opportunity_score": store.get("opportunity_score"),
        "score_reason": store.get("score_reason"),
        "problems": store.get("problems", []),
        "doing_well": store.get("doing_well", []),
        "audit_ok": store.get("audit_ok", False),
        "audit_status": store.get("audit_status"),
        "audit_error": store.get("audit_error"),
        "verification": {
            "issue": verification.get("issue"),
            "method": verification.get("method"),
            "held_up": verification.get("held_up"),
            "detail": verification.get("detail"),
        },
        "outreach": {
            "subject": outreach.get("subject", ""),
            "body": outreach.get("body", ""),
            "problems_referenced": outreach.get("problems_referenced", []),
            "source": outreach.get("source"),
        },
        "decision": store.get("decision", "pending"),
    }


def _on_store(store: dict):
    """Called by the pipeline whenever a store is created or updated."""
    with STATE_LOCK:
        for i, existing in enumerate(STATE["stores"]):
            if existing["url"] == store["url"]:
                STATE["stores"][i] = _public_store(store)
                break
        else:
            STATE["stores"].append(_public_store(store))
        STATE["stores"].sort(key=lambda s: (s["rank"] or 999, s["id"] or 0))


def _run_worker(target: int):
    try:
        result = run_pipeline(
            target_count=target, emit=_log, on_store=_on_store
        )
        with STATE_LOCK:
            RESULTS["latest"] = result
            STATE["stores"] = [_public_store(s) for s in result["stores"]]
            STATE["run_tag"] = result["run_tag"]
            STATE["total_tasks"] = result["total_tasks"]
            STATE["total_steps"] = result["total_steps"]
            STATE["status"] = "done"
            STATE["phase"] = "awaiting approval"
            STATE["finished_at"] = datetime.now(timezone.utc).isoformat()
        _log("Run complete. Approve or skip each store below.")
    except CoastyError as exc:
        with STATE_LOCK:
            STATE["status"] = "error"
            STATE["phase"] = ""
            STATE["error"] = str(exc)
            STATE["finished_at"] = datetime.now(timezone.utc).isoformat()
        _log(f"Run failed: {exc}")
    except Exception as exc:  # noqa: BLE001 - surface anything to the UI
        with STATE_LOCK:
            STATE["status"] = "error"
            STATE["phase"] = ""
            STATE["error"] = f"Unexpected error: {exc}"
            STATE["finished_at"] = datetime.now(timezone.utc).isoformat()
        _log(f"Run failed unexpectedly: {exc}")


RESULTS: dict = {"latest": None}


# ---------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------

def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        # Browser session, or an X-Access-Key header for API use.
        if session.get("identity"):
            return view(*args, **kwargs)
        header_key = request.headers.get("X-Access-Key")
        identity = access.verify_key(header_key) if header_key else None
        if identity:
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"error": "unauthorized"}), 401
        return redirect(url_for("login", next=request.path))
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        identity = access.verify_key(request.form.get("key", ""))
        if identity:
            session.clear()
            session["identity"] = identity
            session.permanent = False
            target = request.args.get("next") or url_for("index")
            # Only ever redirect within this app.
            if not target.startswith("/"):
                target = url_for("index")
            return redirect(target)
        return render_template("login.html", error="That key was not accepted."), 401
    return render_template("login.html", error=None)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------
# Views and API
# ---------------------------------------------------------------------

@app.route("/")
@login_required
def index():
    identity = session.get("identity") or {"label": "api", "role": "member"}
    return render_template(
        "index.html",
        identity=identity,
        default_target=DAILY_TARGET,
        max_target=MAX_TARGET,
        seen_count=len(load_seen_stores(SEEN_STORES_FILE)),
    )


@app.route("/api/state")
@login_required
def api_state():
    with STATE_LOCK:
        return jsonify({
            "status": STATE["status"],
            "phase": STATE["phase"],
            "started_at": STATE["started_at"],
            "finished_at": STATE["finished_at"],
            "target": STATE["target"],
            "error": STATE["error"],
            "run_tag": STATE["run_tag"],
            "total_tasks": STATE["total_tasks"],
            "total_steps": STATE["total_steps"],
            "report_path": STATE["report_path"],
            "log": STATE["log"][-200:],
            "stores": STATE["stores"],
        })


@app.route("/api/run", methods=["POST"])
@login_required
def api_run():
    with STATE_LOCK:
        if STATE["status"] == "running":
            return jsonify({"error": "A run is already in progress."}), 409

    payload = request.get_json(silent=True) or {}
    try:
        target = int(payload.get("target", DAILY_TARGET))
    except (TypeError, ValueError):
        return jsonify({"error": "target must be a number"}), 400
    target = max(1, min(MAX_TARGET, target))

    if not os.environ.get("COASTY_API_KEY"):
        return jsonify({"error": "COASTY_API_KEY is not set on the server."}), 500

    identity = session.get("identity") or {"label": "api"}
    _reset_state(target, identity.get("label", "unknown"))
    _log(f"Starting run for {target} new store(s), requested by "
         f"{identity.get('label')}")

    threading.Thread(target=_run_worker, args=(target,), daemon=True).start()
    return jsonify({"ok": True, "target": target})


@app.route("/api/stores/<int:store_id>/decision", methods=["POST"])
@login_required
def api_decision(store_id: int):
    payload = request.get_json(silent=True) or {}
    decision = str(payload.get("decision", "")).lower()
    if decision not in ("approved", "skipped", "pending"):
        return jsonify({"error": "decision must be approved, skipped or pending"}), 400

    with STATE_LOCK:
        result = RESULTS.get("latest")
        found = False
        if result:
            for store in result["stores"]:
                if store["id"] == store_id:
                    store["decision"] = decision
                    found = True
        for store in STATE["stores"]:
            if store["id"] == store_id:
                store["decision"] = decision
                found = True
        if not found:
            return jsonify({"error": "unknown store"}), 404
    return jsonify({"ok": True, "decision": decision})


@app.route("/api/report", methods=["POST"])
@login_required
def api_report():
    with STATE_LOCK:
        result = RESULTS.get("latest")
        if not result:
            return jsonify({"error": "No completed run to report on."}), 400
        path = write_report(result, REPORT_FILE)
        STATE["report_path"] = path
        approved = sum(1 for s in result["stores"]
                       if s.get("decision") == "approved")
    _log(f"Report written to {path} ({approved} approved)")
    return jsonify({"ok": True, "path": path, "approved": approved})


@app.route("/api/report/download")
@login_required
def api_report_download():
    path = os.path.abspath(REPORT_FILE)
    if not os.path.exists(path):
        return jsonify({"error": "No report has been saved yet."}), 404
    return send_file(path, as_attachment=True,
                     download_name="audit_report.md")


def _preflight():
    if not access.owner_key():
        raise SystemExit(
            "Refusing to start: APP_ACCESS_KEY is not set, so the dashboard "
            "would be open to anyone.\n"
            'Set one first, e.g.:\n'
            '  export APP_ACCESS_KEY="$(python3 -c \'import secrets;'
            "print(secrets.token_urlsafe(32))')\"\n"
        )
    if not os.environ.get("COASTY_API_KEY"):
        print("WARNING: COASTY_API_KEY is not set — the dashboard will load "
              "but runs will fail until you set it.", flush=True)
    if not os.environ.get("APP_SECRET_KEY"):
        print("NOTE: APP_SECRET_KEY is not set, so a random one was generated. "
              "Sessions will end when the server restarts.", flush=True)


if __name__ == "__main__":
    _preflight()
    host = os.environ.get("APP_HOST", "127.0.0.1")
    port = int(os.environ.get("APP_PORT", "5000"))
    print(f"\nDashboard on http://{host}:{port}  (sign in with APP_ACCESS_KEY)\n",
          flush=True)
    app.run(host=host, port=port, debug=False, threaded=True)
