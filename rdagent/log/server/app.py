import logging
import os
import random
import re
import threading
import csv
import traceback
from urllib.parse import quote as url_quote
from collections import defaultdict
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from multiprocessing import Process, Queue
from pathlib import Path
from queue import Empty

import pandas as pd
import randomname
import typer
from flask import Flask, jsonify, request, send_file, send_from_directory
from flask_cors import CORS
from werkzeug.utils import secure_filename

from rdagent.core.region_config import (
    benchmark_catalog_path,
    is_prediction_pool,
    prediction_pool_name,
    read_benchmark_instruments,
    read_prediction_pool_csv,
    resolve_prediction_pool_file,
)
from rdagent.log.server.qlib_script_api import api as qlib_script_api
from rdagent.log.storage import FileStorage
from rdagent.log.ui.conf import UI_SETTING
from rdagent.log.ui.storage import WebStorage

app = Flask(__name__, static_folder=str(Path(UI_SETTING.static_path).resolve()))
app.register_blueprint(qlib_script_api)
CORS(app)
app.config["UI_SERVER_PORT"] = 19899

_YELLOW = "\033[33m"
_RESET = "\033[0m"


class _YellowWarningFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        if record.levelno == logging.WARNING:
            record.levelname = f"{_YELLOW}{record.levelname}{_RESET}"
        return super().format(record)


def _configure_app_logger() -> None:
    formatter = _YellowWarningFormatter(
        fmt="[%(asctime)s] %(levelname)s in %(module)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for handler in app.logger.handlers:
        handler.setFormatter(formatter)


_configure_app_logger()


_TARGETS_WITHOUT_USER_INTERACTION = {"general_model", "fin_factor_report"}


class RDAgentTask:
    def __init__(
        self,
        target_name: str,
        kwargs: dict,
        stdout_path: str,
        log_trace_path: str,
        scenario: str,
        trace_name: str,
        ui_server_port: int | None = None,
        create_process: bool = True,
    ) -> None:
        self.target_name = target_name
        self.kwargs = kwargs
        self.stdout_path = stdout_path
        self.log_trace_path = log_trace_path
        self.scenario = scenario
        self.trace_name = trace_name
        self.ui_server_port = ui_server_port
        self.process: Process | None = None

        # Two IPC queues for user interaction.
        # - `user_request_q`: rdagent subprocess -> server (dicts to render on frontend)
        # - `user_response_q`: server -> rdagent subprocess (user input dicts)
        # NOTE: Use multiprocessing.Queue because rdagent is started as a separate process.
        self.user_request_q: Queue = Queue(maxsize=1024)
        self.user_response_q: Queue = Queue(maxsize=1024)

        if create_process:
            self.process = Process(
                target=self._run,
                name=f"rdagent:{self.scenario}:{self.trace_name}",
            )
        self.messages: list[dict] = []
        self.pointers: defaultdict[str, int] = defaultdict(int)

    def start(self) -> None:
        if self.process is not None:
            self.process.start()

    def is_alive(self) -> bool:
        return self.process is not None and self.process.is_alive()

    def get_end_code(self) -> int:
        if self.process is None or self.process.exitcode is None:
            return 0
        return self.process.exitcode

    def stop(self) -> None:
        if self.process is not None and self.process.is_alive():
            self.process.terminate()
            self.process.join()

        # Best-effort cleanup for IPC queues.
        for q in (self.user_request_q, self.user_response_q):
            try:
                q.cancel_join_thread()
            except Exception:
                pass
            try:
                q.close()
            except Exception:
                pass

    def _run(self) -> None:
        from rdagent.log.conf import LOG_SETTINGS

        LOG_SETTINGS.set_ui_server_port(self.ui_server_port)

        from rdagent.log import rdagent_logger

        rdagent_logger.refresh_storages_from_settings()
        rdagent_logger.set_storages_path(self.log_trace_path)
        Path(self.stdout_path).parent.mkdir(parents=True, exist_ok=True)
        with open(self.stdout_path, "w") as log_file:
            with redirect_stdout(log_file), redirect_stderr(log_file):
                rdagent_logger.rebind_console_to_current_streams()
                try:
                    # Only interactive targets should receive IPC queues.
                    if self.target_name not in _TARGETS_WITHOUT_USER_INTERACTION:
                        self.kwargs.setdefault(
                            "user_interaction_queues",
                            (self.user_request_q, self.user_response_q),
                        )

                    if self.target_name == "data_science":
                        from rdagent.app.data_science.loop import main as data_science

                        data_science(**self.kwargs)
                    elif self.target_name == "general_model":
                        from rdagent.app.general_model.general_model import (
                            extract_models_and_implement as general_model,
                        )

                        general_model(**self.kwargs)
                    elif self.target_name == "fin_factor":
                        from rdagent.app.qlib_rd_loop.factor import main as fin_factor

                        fin_factor(**self.kwargs)
                    elif self.target_name == "fin_factor_report":
                        from rdagent.app.qlib_rd_loop.factor_from_report import (
                            main as fin_factor_report,
                        )

                        fin_factor_report(**self.kwargs)
                    elif self.target_name == "fin_model":
                        from rdagent.app.qlib_rd_loop.model import main as fin_model

                        fin_model(**self.kwargs)
                    elif self.target_name == "fin_quant":
                        from rdagent.app.qlib_rd_loop.quant import main as fin_quant

                        fin_quant(**self.kwargs)
                    else:
                        raise ValueError(f"Unknown target: {self.target_name}")
                except Exception:
                    traceback.print_exc()


rdagent_processes: dict[str, RDAgentTask] = {}
log_folder_path = Path(UI_SETTING.trace_folder).absolute()


def _drain_user_requests_into_messages(task: RDAgentTask) -> None:
    """Move a single pending user-interaction request into `task.messages`.

    Assumption: each rdagent process only has one active request at a time.
    """

    try:
        req = task.user_request_q.get_nowait()
    except Empty:
        return
    except Exception:
        return

    # Standardize the message shape for the frontend.
    # The agent can send either a full message dict, or a raw content dict.
    if isinstance(req, dict) and {"tag", "timestamp", "content"}.issubset(req.keys()):
        msg = req
    else:
        msg = {
            "tag": "user_interaction.request",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "content": req,
        }
    task.messages.append(msg)


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "favicon.ico", mimetype="image/vnd.microsoft.icon")


@app.route("/custom_factors")
def custom_factors():
    """Return user-maintained custom factor definitions from ~/.rd-agent/factors.json.

    The file is a JSON object mapping factor name -> qlib expression, e.g.
    {"my_mom_20": "Ref($close, 20)/$close - 1"}. Missing file or invalid JSON
    returns an empty dict so the frontend Custom tab can render gracefully.
    """
    factors_file = Path.home() / ".rd-agent" / "factors.json"
    if not factors_file.exists():
        return jsonify({})
    try:
        import json

        with factors_file.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return jsonify({"error": "factors.json must be a JSON object of name -> expression"}), 400
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": f"Failed to read factors.json: {e}"}), 500


def _normalize_static_request_path(fn: str) -> str:
    # Strip a leading static_path prefix from the request path (supports both
    # relative ("./git_ignore_folder/static/...") and absolute paths).
    prefix = UI_SETTING.static_path
    # Normalize to a posix-style relative segment for prefix matching
    rel_prefix = prefix.lstrip("./").lstrip("/")
    if rel_prefix and fn.startswith(f"{rel_prefix}/"):
        return fn[len(rel_prefix) + 1 :]
    return fn


def _get_or_create_task(trace_id: str) -> RDAgentTask:
    task = rdagent_processes.get(trace_id)
    if task is None:
        task = RDAgentTask(
            target_name="",
            kwargs={},
            stdout_path="",
            log_trace_path=trace_id,
            scenario="",
            trace_name="",
            ui_server_port=None,
            create_process=False,
        )
        rdagent_processes[trace_id] = task
    return task


def _resolve_stdout_path(trace_id: str) -> Path | None:
    normalized_trace_id = str(trace_id or "").strip()
    if not normalized_trace_id:
        return None

    task = rdagent_processes.get(str(log_folder_path / normalized_trace_id))
    if task is None or not task.stdout_path:
        return None

    stdout_path = Path(task.stdout_path).resolve()

    try:
        if os.path.commonpath([str(stdout_path), str(log_folder_path)]) != str(log_folder_path):
            return None
    except ValueError:
        return None

    return stdout_path


def read_trace(log_path: Path, id: str = "") -> None:
    fs = FileStorage(log_path)
    ws = WebStorage(port=1, path=log_path)
    task = _get_or_create_task(id)
    task.messages = []
    last_timestamp = None
    for msg in fs.iter_msg():
        data = ws._obj_to_json(obj=msg.content, tag=msg.tag, id=id, timestamp=msg.timestamp.isoformat())
        if data:
            if isinstance(data, list):
                for d in data:
                    task.messages.append(d["msg"])
                    last_timestamp = msg.timestamp
            else:
                task.messages.append(data["msg"])
                last_timestamp = msg.timestamp

    now = datetime.now(timezone.utc)
    if last_timestamp and (now - last_timestamp).total_seconds() > 1800:
        task.messages.append(
            {
                "tag": "END",
                "timestamp": now.isoformat(),
                "content": {"error_msg": "Trace session has ended.", "end_code": 0},
            }
        )


def _collect_existing_trace_ids(trace_root: Path) -> list[str]:
    """Return trace ids that should be visible in the UI history panel."""

    if not trace_root.exists():
        return []

    trace_ids: list[str] = []
    for trace_dir in sorted(trace_root.glob("*/*"), key=lambda p: str(p)):
        if not trace_dir.is_dir():
            continue
        if "uploads" in trace_dir.relative_to(trace_root).parts:
            continue
        if not any(trace_dir.rglob("*.pkl")):
            continue

        trace_ids.append(trace_dir.relative_to(trace_root).as_posix())

    return trace_ids


def _load_existing_traces(trace_root: Path) -> None:
    """Load persisted traces into memory so the UI survives a server restart."""

    for trace_id in _collect_existing_trace_ids(trace_root):
        trace_dir = trace_root / trace_id

        try:
            read_trace(trace_dir, id=str(trace_dir))
        except Exception:
            app.logger.exception("Failed to load trace from %s", trace_dir)


@app.route("/trace", methods=["POST"])
def update_trace():
    data = request.get_json()
    trace_id = data.get("id")
    return_all = data.get("all")
    reset = data.get("reset")
    msg_num = random.randint(1, 10)
    app.logger.info(data)
    log_folder_path = Path(UI_SETTING.trace_folder).absolute()
    if not trace_id:
        return jsonify({"error": "Trace ID is required"}), 400
    trace_id = str(log_folder_path / trace_id)

    task = _get_or_create_task(trace_id)

    # Make sure any pending user-interaction requests are visible to the frontend.
    _drain_user_requests_into_messages(task)

    if task.process is not None and not task.is_alive():
        if not task.messages or task.messages[-1].get("tag") != "END":
            task.messages.append(
                {
                    "tag": "END",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "content": {
                        "error_msg": "RD-Agent process has completed.",
                        "end_code": task.get_end_code(),
                    },
                }
            )
            app.logger.warning(f"Process for {trace_id} has ended.")

    user_ip = request.remote_addr

    if reset:
        task.pointers[user_ip] = 0

    start_pointer = task.pointers[user_ip]
    end_pointer = start_pointer + msg_num
    if end_pointer > len(task.messages) or return_all:
        end_pointer = len(task.messages)

    returned_msgs = task.messages[start_pointer:end_pointer]
    task.pointers[user_ip] = end_pointer
    if returned_msgs:
        app.logger.info([msg["tag"] for msg in returned_msgs])
    return jsonify(returned_msgs), 200


@app.route("/stdout", methods=["GET"])
def download_stdout_file():
    trace_id = request.args.get("id", "")
    stdout_path = _resolve_stdout_path(trace_id)

    if stdout_path is None:
        return jsonify({"error": "Trace ID is required or invalid"}), 400
    if not stdout_path.exists() or not stdout_path.is_file():
        return jsonify({"error": "Stdout file not found"}), 404

    return send_file(
        stdout_path,
        as_attachment=True,
        download_name=stdout_path.name,
        mimetype="text/plain",
    )


@app.route("/traces", methods=["GET"])
def list_traces():
    """Return trace ids that are available for history browsing."""

    trace_ids = _collect_existing_trace_ids(log_folder_path)
    return jsonify(trace_ids), 200


def _resolve_trace_dir(trace_id: str) -> Path | None:
    """Resolve a trace_id to its absolute directory, safely under log_folder_path."""
    normalized = str(trace_id or "").strip()
    if not normalized:
        return None
    trace_dir = (log_folder_path / normalized).resolve()
    try:
        trace_dir.relative_to(log_folder_path.resolve())
    except ValueError:
        return None
    if not trace_dir.exists() or not trace_dir.is_dir():
        return None
    return trace_dir


def _resolve_ws_root_for_trace(trace_dir: Path) -> Path:
    """Walk up from trace_dir to find a sibling 'RD-Agent_workspace' directory.

    Falls back to the configured default when not found (so the path-whitelist
    check in execute_deletion still has something to compare against).
    """
    from rdagent.core.conf import RD_AGENT_SETTINGS

    candidate = trace_dir.parent
    for _ in range(5):
        sibling_ws = candidate / "RD-Agent_workspace"
        if sibling_ws.exists() and sibling_ws.is_dir():
            return sibling_ws
        if candidate.parent == candidate:
            break
        candidate = candidate.parent
    return RD_AGENT_SETTINGS.workspace_path


@app.route("/trace/artifacts", methods=["GET"])
def list_trace_artifacts():
    """List mlruns model artifacts produced by the given trace.

    Query: ?trace_id=Finance Model Implementation/steel-jarhead
    Returns: {"artifacts": [{relative_path, size_bytes, size_human, workspace_uuid, download_url}, ...]}
    """
    from rdagent.app.utils.workspace import (
        WORKSPACE_ARTIFACT_SIZE_LIMIT,
        collect_artifacts_for_workspace,
        collect_workspace_uuids_for_trace,
        human_readable_bytes,
    )

    trace_id = request.args.get("trace_id", "").strip()
    trace_dir = _resolve_trace_dir(trace_id)
    if trace_dir is None:
        return jsonify({"error": "Trace ID is required or invalid"}), 400

    ws_root = _resolve_ws_root_for_trace(trace_dir)
    uuids = collect_workspace_uuids_for_trace(trace_dir)

    artifacts: list[dict] = []
    for u in sorted(uuids):
        ws_path = ws_root / u
        if not ws_path.exists():
            continue
        for a in collect_artifacts_for_workspace(ws_path):
            too_large = a.size_bytes > WORKSPACE_ARTIFACT_SIZE_LIMIT
            artifacts.append(
                {
                    "relative_path": a.relative_path,
                    "size_bytes": a.size_bytes,
                    "size_human": human_readable_bytes(a.size_bytes),
                    "workspace_uuid": u,
                    "absolute_path": str(a.absolute_path),
                    "too_large": too_large,
                    "download_url": (
                        None
                        if too_large
                        else (
                            f"/trace/artifact/download?"
                            f"trace_id={url_quote(trace_id, safe='')}"
                            f"&uuid={u}&path={url_quote(a.relative_path, safe='')}"
                        )
                    ),
                }
            )
    return jsonify({"artifacts": artifacts, "count": len(artifacts)}), 200


@app.route("/trace/artifact/download", methods=["GET"])
def download_trace_artifact():
    """Download a single mlruns artifact file produced by the given trace.

    Query: ?trace_id=...&uuid=<32hex>&path=<exp>/<rec>/<relative_path>
    """
    trace_id = request.args.get("trace_id", "").strip()
    uuid = request.args.get("uuid", "").strip()
    rel_path = request.args.get("path", "").strip()

    if not trace_id or not uuid or not rel_path:
        return jsonify({"error": "trace_id, uuid and path are required"}), 400

    trace_dir = _resolve_trace_dir(trace_id)
    if trace_dir is None:
        return jsonify({"error": "Trace not found"}), 404

    # Validate uuid shape (32 hex) to prevent path traversal.
    if not re.fullmatch(r"[a-f0-9]{32}", uuid):
        return jsonify({"error": "Invalid uuid"}), 400

    ws_root = _resolve_ws_root_for_trace(trace_dir)
    ws_path = ws_root / uuid
    try:
        ws_path.resolve().relative_to(ws_root.resolve())
    except ValueError:
        return jsonify({"error": "workspace path escapes workspace root"}), 400
    if not ws_path.exists() or not ws_path.is_dir():
        return jsonify({"error": "workspace not found"}), 404

    # rel_path is <exp>/<rec>/<...>/<filename>; artifacts live under
    # <ws>/mlruns/<exp>/<rec>/artifacts/<...>. Reconstruct the absolute path.
    parts = rel_path.split("/")
    if len(parts) < 3:
        return jsonify({"error": "Invalid artifact path"}), 400
    exp, rec, rest = parts[0], parts[1], parts[2:]
    abs_path = ws_path / "mlruns" / exp / rec / "artifacts"
    for segment in rest:
        # Reject absolute, parent, and empty segments.
        if segment in ("", ".", "..") or "/" in segment:
            return jsonify({"error": "Invalid artifact path"}), 400
        abs_path = abs_path / segment
    try:
        abs_path.resolve().relative_to((ws_path / "mlruns").resolve())
    except ValueError:
        return jsonify({"error": "artifact path escapes mlruns"}), 400
    if not abs_path.exists() or not abs_path.is_file():
        return jsonify({"error": "Artifact file not found"}), 404

    return send_file(
        abs_path,
        as_attachment=True,
        download_name=abs_path.name,
        mimetype="application/octet-stream",
    )


@app.route("/trace/delete", methods=["POST"])
def delete_trace():
    """Delete a trace task together with its associated workspaces and cache.

    Request JSON body:
      {"trace_id": "Finance Whole Pipeline/tart-parapet", "execute": true}

    Safety:
    - Default (no "execute" or false) returns a dry-run plan without touching the filesystem.
    - "execute": true performs the actual deletion.
    - Active-trace protection: refuses to delete a trace whose files were modified
      within the last hour (pipeline may still be running).
    - Reference counting: workspaces shared with other traces are kept until the
      current trace is their last referencer.
    """
    data = request.get_json(silent=True) or {}
    trace_id = str(data.get("trace_id", "")).strip()
    do_execute = bool(data.get("execute", False))

    if not trace_id:
        return jsonify({"error": "trace_id is required"}), 400

    trace_dir = _resolve_trace_dir(trace_id)
    if trace_dir is None:
        return jsonify({"error": f"trace not found: {trace_id}"}), 404

    from rdagent.app.utils.workspace import (
        execute_deletion,
        human_readable_bytes,
        plan_deletion,
    )
    from rdagent.core.conf import RD_AGENT_SETTINGS

    derived_ws_root = _resolve_ws_root_for_trace(trace_dir)
    original_ws_path = RD_AGENT_SETTINGS.workspace_path
    try:
        RD_AGENT_SETTINGS.workspace_path = derived_ws_root
        plan = plan_deletion(trace_dir, keep_trace=False)
    finally:
        RD_AGENT_SETTINGS.workspace_path = original_ws_path

    plan_summary = {
        "trace_id": trace_id,
        "workspaces_to_delete": [str(p) for p in plan.workspaces_to_delete],
        "workspace_count": len(plan.workspaces_to_delete),
        "cross_trace_shared_kept": [
            {
                "uuid": s.uuid,
                "refcount": s.refcount,
                "remaining_traces": s.remaining_traces,
            }
            for s in plan.cross_trace_shared_kept
        ],
        "cache_entries_to_delete": len(plan.cache_entries_to_delete),
        "skipped_invalid_paths": [str(p) for p in plan.skipped_invalid_paths],
        "total_bytes": plan.total_bytes,
        "total_bytes_human": human_readable_bytes(plan.total_bytes),
    }

    if not do_execute:
        return jsonify({"dry_run": True, "plan": plan_summary}), 200

    original_ws_path_2 = RD_AGENT_SETTINGS.workspace_path
    try:
        RD_AGENT_SETTINGS.workspace_path = _resolve_ws_root_for_trace(trace_dir)
        result = execute_deletion(plan)
    finally:
        RD_AGENT_SETTINGS.workspace_path = original_ws_path_2
    return jsonify(
        {
            "dry_run": False,
            "refused": result.refused,
            "reason": result.reason,
            "deleted_workspaces": [str(p) for p in result.deleted_workspaces],
            "deleted_workspace_count": len(result.deleted_workspaces),
            "deleted_cache_entries": len(result.deleted_cache_entries),
            "trace_dir_deleted": result.trace_dir_deleted,
            "cross_trace_shared_kept": [
                {
                    "uuid": s.uuid,
                    "refcount": s.refcount,
                    "remaining_traces": s.remaining_traces,
                }
                for s in result.cross_trace_shared_kept
            ],
            "skipped_invalid_paths": [str(p) for p in result.skipped_invalid_paths],
            "reclaimed_bytes": result.reclaimed_bytes,
            "reclaimed_bytes_human": human_readable_bytes(result.reclaimed_bytes),
        }
    ), 200


@app.route("/upload", methods=["POST"])
def upload_file():
    # 获取请求体中的字段
    global rdagent_processes
    scenario = request.form.get("scenario")
    files = request.files.getlist("files")
    competition = request.form.get("competition")
    loop_n = request.form.get("loops")
    all_duration = request.form.get("all_duration")
    region = request.form.get("region")
    market = request.form.get("market")
    benchmark = request.form.get("benchmark")

    # scenario = "Data Science Loop"
    if scenario == "Data Science":
        competition = competition[10:]  # Eg. MLE-Bench:aerial-cactus-competition
        trace_name = f"{competition}-{randomname.get_name()}"
    else:
        trace_name = randomname.get_name()
    trace_files_path = log_folder_path / "uploads" / scenario / trace_name

    log_trace_path = (log_folder_path / scenario / trace_name).absolute()
    stdout_path = log_folder_path / scenario / f"{trace_name}.log"
    if not stdout_path.exists():
        stdout_path.parent.mkdir(parents=True, exist_ok=True)

    # save files
    for file in files:
        if file:
            p = (log_folder_path / "uploads" / scenario / trace_name).resolve()
            sanitized_filename = secure_filename(file.filename)  # Sanitize filename
            target_path = (p / sanitized_filename).resolve()  # Normalize target path
            # Ensure target_path is within the allowed base directory
            if os.path.commonpath([str(target_path), str(p)]) == str(p) and target_path.is_file() == False:
                if not p.exists():
                    p.mkdir(parents=True, exist_ok=True)
                file.save(target_path)
            else:
                return jsonify({"error": "Invalid file path"}), 400

    target_name = None
    kwargs = {}
    loop_n_val = int(loop_n) if loop_n else None
    all_duration_val = f"{all_duration}h" if all_duration else None

    if scenario == "Finance Data Building":
        target_name = "fin_factor"
        kwargs = {
            "loop_n": loop_n_val,
            "all_duration": all_duration_val,
            "base_features_path": str(trace_files_path),
            "region": region,
            "market": market,
            "benchmark": benchmark,
        }
    if scenario == "Finance Model Implementation":
        target_name = "fin_model"
        kwargs = {
            "loop_n": loop_n_val,
            "all_duration": all_duration_val,
            "base_features_path": str(trace_files_path),
            "region": region,
            "market": market,
            "benchmark": benchmark,
        }
    if scenario == "Finance Whole Pipeline":
        target_name = "fin_quant"
        kwargs = {
            "loop_n": loop_n_val,
            "all_duration": all_duration_val,
            "base_features_path": str(trace_files_path),
            "region": region,
            "market": market,
            "benchmark": benchmark,
        }
    if scenario == "Finance Data Building (Reports)":
        target_name = "fin_factor_report"
        kwargs = {"report_folder": str(trace_files_path), "all_duration": all_duration_val}
    if scenario == "General Model Implementation":
        if len(files) == 0:  # files is one link
            rfp = request.form.get("files")[0]
        else:  # one file is uploaded
            rfp = str(trace_files_path / files[0].filename)
        target_name = "general_model"
        kwargs = {"report_file_path": rfp}
    if scenario == "Data Science":
        target_name = "data_science"
        kwargs = {"competition": competition, "loop_n": loop_n_val, "timeout": all_duration_val}

    if target_name is None:
        return jsonify({"error": "Unknown scenario"}), 400

    app.logger.info(f"Started process for {log_trace_path} with target: {target_name}, kwargs: {kwargs}")
    if market:
        app.logger.warning(f"[upload] scenario={scenario} region={region} market={market}")
    else:
        app.logger.warning(f"[upload] scenario={scenario} region={region} market=(not set, will use region default)")
    if benchmark:
        app.logger.warning(f"[upload] scenario={scenario} region={region} benchmark={benchmark}")
    else:
        app.logger.warning(f"[upload] scenario={scenario} region={region} benchmark=(not set, will use region default)")
    task = RDAgentTask(
        target_name=target_name,
        kwargs=kwargs,
        stdout_path=str(stdout_path),
        log_trace_path=str(log_trace_path),
        scenario=scenario,
        trace_name=trace_name,
        ui_server_port=app.config["UI_SERVER_PORT"],
    )
    task.start()
    app.logger.warning(f"Task {log_trace_path} started.")
    rdagent_processes[str(log_trace_path)] = task
    return (
        jsonify(
            {
                "id": f"{scenario}/{trace_name}",
            }
        ),
        200,
    )


@app.route("/receive", methods=["POST"])
def receive_msgs():
    try:
        data = request.get_json()
        if not data:
            return jsonify({"error": "No JSON data received"}), 400
    except Exception as e:
        return jsonify({"error": "Internal Server Error"}), 500

    if isinstance(data, list):
        for d in data:
            task = _get_or_create_task(d["id"])
            task.messages.append(d["msg"])
    else:
        task = _get_or_create_task(data["id"])
        task.messages.append(data["msg"])

    return jsonify({"status": "success"}), 200


@app.route("/user_interaction/submit", methods=["POST"])
def submit_user_interaction_response():
    """Frontend submits a user response; server forwards it to the rdagent subprocess via IPC queue."""
    data = request.get_json(silent=True) or {}
    trace_id = data.get("id")
    payload = data.get("payload")

    if not trace_id:
        return jsonify({"error": "Trace ID is required"}), 400
    if payload is None:
        return jsonify({"error": "Missing 'payload'"}), 400

    trace_id = str(log_folder_path / trace_id)
    task = _get_or_create_task(trace_id)

    try:
        task.user_response_q.put(payload, block=False)
    except Exception as e:
        return jsonify({"error": f"Failed to enqueue user response: {e}"}), 500

    return jsonify({"status": "success"}), 200


@app.route("/control", methods=["POST"])
def control_process():
    global rdagent_processes
    data = request.get_json()
    app.logger.info(data)
    if not data or "id" not in data or "action" not in data:
        return jsonify({"error": "Missing 'id' or 'action' in request"}), 400

    id = str(log_folder_path / data["id"])
    action = data["action"]

    if action != "stop":
        return jsonify({"error": "Only 'stop' action is supported"}), 400

    if id not in rdagent_processes or rdagent_processes[id] is None:
        return jsonify({"error": "No running process for given id"}), 400

    task = rdagent_processes[id]

    if task.process is None:
        return jsonify({"error": "No running process for given id"}), 400

    try:
        if task.is_alive():
            task.stop()

        if not task.messages or task.messages[-1].get("tag") != "END":
            task.messages.append(
                {
                    "tag": "END",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "content": {"error_msg": "RD-Agent process was stopped by user.", "end_code": -1},
                }
            )
            app.logger.warning(f"Process for {id} has been stopped.")
        return jsonify({"status": "stopped"}), 200
    except Exception as e:
        return jsonify({"error": f"Failed to {action} process, {e}"}), 500


@app.route("/test", methods=["GET"])
def test():
    # return 'Hello, World!'
    msgs = {k: [i["tag"] for i in task.messages] for k, task in rdagent_processes.items()}
    pointers = {k: dict(task.pointers) for k, task in rdagent_processes.items()}
    return jsonify({"msgs": msgs, "pointers": pointers}), 200


# ---------- Qlib Data Provider (init once per region, reused) ----------

_qlib_registry: dict[str, "QlibDataProvider"] = {}
_qlib_failed_regions: dict[str, str] = {}
_qlib_lock = threading.Lock()


def _num(v) -> float | None:
    """Coerce a numpy/pandas scalar to a Python float, None if NaN/missing."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    import math
    return None if math.isnan(f) else f


# ---------- Prediction scores ----------
# Prediction CSVs hold date,rank,code,name,score,action per symbol. The
# market→path mapping comes from region config `predictions` (see
# rdagent/core/region_config.py); unconfigured markets fall back to the legacy
# convention <PREDICTION_ROOT>/<market>_valueback/predictions_YYYY-MM-DD.csv.

PREDICTION_ROOT = Path(os.environ.get("PREDICTION_ROOT", "/data/win_share"))
_pred_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_pred_lock = threading.Lock()
_PRED_FILE_RE = re.compile(r"^predictions_(\d{4}-\d{2}-\d{2})\.csv$", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_pred_date_param(raw: str | None) -> tuple[str | None, bool]:
    val = (raw or "").strip()
    if not val:
        return None, True
    if not _ISO_DATE_RE.match(val):
        return None, False
    try:
        datetime.strptime(val, "%Y-%m-%d")
    except ValueError:
        return None, False
    return val, True


def _predictions_date(path: Path) -> str | None:
    """Infer the prediction date from the filename (predictions_YYYY-MM-DD.csv)."""
    m = _PRED_FILE_RE.match(path.name)
    return m.group(1) if m else None


def _load_predictions(
    market: str,
    prediction_dirs: dict | None = None,
    as_of: str | None = None,
) -> dict | None:
    """Load the predictions CSV for a market, matched to a snapshot date.

    Source resolution: region config `predictions` mapping (dir or csv file)
    first, then <PREDICTION_ROOT>/<market>_valueback/. File date is inferred
    from the filename (predictions_YYYY-MM-DD.csv). `as_of` (the snapshot date)
    selects the latest file whose date <= as_of, so the scores shown correspond
    to the date being viewed; without `as_of` the latest file is used. Returns
    {"date": "YYYY-MM-DD", "rows": {"CODE": {"rank", "score", "action"}}} or
    None when no data exists. Cached per (market, path); re-reads the file only
    when its mtime changes.
    """
    src: Path | None = None
    if prediction_dirs and market in prediction_dirs:
        src = Path(str(prediction_dirs[market])).expanduser()
    if src is None or not src.exists():
        src = PREDICTION_ROOT / f"{market}_valueback"
    if src.is_file():
        latest = src
    elif src.is_dir():
        dated = sorted(
            (p for p in src.glob("predictions_*.csv") if _predictions_date(p)),
            key=lambda p: _predictions_date(p) or "",
        )
        if not dated:
            return None
        if as_of:
            eligible = [p for p in dated if (_predictions_date(p) or "") <= as_of]
            if not eligible:
                return None
            latest = eligible[-1]
        else:
            latest = dated[-1]
    else:
        return None
    key = (market, str(latest))
    try:
        mtime = latest.stat().st_mtime
    except OSError:
        return None
    with _pred_lock:
        cached = _pred_cache.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
        rows: dict[str, dict] = {}
        with open(latest, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                code = (row.get("code") or "").strip().upper()
                if not code:
                    continue
                rows[code] = {
                    "rank": _num(row.get("rank")),
                    "score": _num(row.get("score")),
                    "action": (row.get("action") or "").strip(),
                }
        data = {"date": _predictions_date(latest) or latest.stem.replace("predictions_", ""), "rows": rows}
        _pred_cache[key] = (mtime, data)
        return data


class QlibDataProvider:
    def __init__(self, region: str):
        from rdagent.core.region_config import get_region_config
        from rdagent.log.server.screening import ScreeningSnapshotCache

        ri = get_region_config(region)
        self.region = region
        self.provider_uri = ri.qlib_data_path
        self.symbols_path = ri.symbols_path
        self.ohlcv_fields = ri.ohlcv_fields if ri.ohlcv_fields else {"open": "$open", "high": "$high", "low": "$low", "close": "$close"}
        self.tech_fields = ri.tech_fields if ri.tech_fields else {"volume": "$volume"}
        self.pit_factors = ri.pit_factors if ri.pit_factors else {}
        self.pit_overlay_fields = ri.pit_overlay_fields if ri.pit_overlay_fields else []
        self.prediction_dirs = ri.predictions if ri.predictions else {}
        self.prediction_pools_dir = ri.prediction_pools_dir
        self.price_adjustment = ri.price_adjustment
        self.chips = ri.chips
        self._price_anchor_cache: dict[tuple[str, str], dict] = {}
        self._prediction_pool_cache: dict[str, tuple[tuple[int, int], list[dict]]] = {}
        self._screening_cache = ScreeningSnapshotCache()
        self._symbols: list[dict] = []
        self._verify_data_dir()
        self._init_qlib()
        self._load_symbols()

    def _verify_data_dir(self) -> None:
        p = Path(self.provider_uri)
        if not p.exists():
            raise ValueError(f"Data directory not found: {self.provider_uri}")
        if not (p / "calendars" / "day.txt").exists():
            raise ValueError(f"Calendar not found: {p / 'calendars' / 'day.txt'}")

    @property
    def data_range(self) -> tuple[str, str]:
        """Return (first_date, last_date) from calendars/day.txt."""
        cal = Path(self.provider_uri) / "calendars" / "day.txt"
        if not cal.exists():
            return ("", "")
        with open(cal, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        if not lines:
            return ("", "")
        return (lines[0], lines[-1])

    def _init_qlib(self) -> None:
        import qlib
        from qlib.data import D

        # Use a STRING provider_uri (not a dict) so qlib sets __DEFAULT_FREQ,
        # which LocalPITProvider relies on to resolve the `financial/` subdir
        # for point-in-time queries. expression_cache=None keeps behavior
        # consistent with the previous init.
        qlib.init(
            provider_uri=self.provider_uri,
            expression_cache=None,
        )
        self.D = D

    def _load_symbols(self) -> None:
        p = Path(self.symbols_path)
        if p.is_file():
            csv_path = p
        elif p.is_dir():
            csv_path = None
            for pat in [f"{self.region}_symbols.csv", f"{self.region}_benchmarks.csv"]:
                candidate = p / pat
                if candidate.exists():
                    csv_path = candidate
                    break
            if csv_path is None:
                for f in p.glob(f"{self.region}_*.csv"):
                    csv_path = f
                    break
        else:
            csv_path = None
        if csv_path is not None:
            symbols = pd.read_csv(csv_path).astype(object)
            # CSV blanks become NaN; emit JSON null so browsers can parse the list.
            # Object dtype keeps numeric columns from coercing None back to NaN.
            self._symbols = symbols.where(pd.notna(symbols), None).to_dict(orient="records")
        else:
            self._symbols = []
        # Load symbol metadata (name + industry) into an in-memory dict so the
        # market-snapshot / symbol dropdown can join without re-reading CSVs.
        # Layered: instruments/*.txt for symbol lists (read on demand),
        # symbols csv for names, industry csv for industry_code/industry_name.
        self._symbols_meta: dict[str, dict] = {}
        self._load_symbols_meta()

    def _load_symbols_meta(self) -> None:
        """Build symbol -> {name, industry_code, industry_name, listing_date}.

        Sources:
          - {symbols_path}/{region}_symbols.csv  -> name, listing_date
          - {industry_csv_path}                  -> industry_code, industry_name
        Missing files are tolerated (fields left empty). Called once at init.
        """
        meta: dict[str, dict] = {}
        # 1. names from symbols csv
        if self._symbols:
            for row in self._symbols:
                sym = row.get("symbol")
                if not sym:
                    continue
                meta[sym] = {
                    "name": row.get("name") or "",
                    "listing_date": row.get("listing_date") or "",
                    "industry_code": "",
                    "industry_name": "",
                }
        # 2. industry from industry csv (overrides empty industry fields)
        from rdagent.core.region_config import get_region_config
        try:
            ri = get_region_config(self.region)
            ind_path = ri.industry_csv_path
        except Exception:
            ind_path = ""
        if ind_path and Path(ind_path).is_file():
            try:
                ind_df = pd.read_csv(ind_path)
                # Keep the latest revision per symbol (max effective_date).
                ind_df = ind_df.sort_values("effective_date").drop_duplicates("symbol", keep="last")
                for _, r in ind_df.iterrows():
                    sym = r.get("symbol")
                    if not sym:
                        continue
                    entry = meta.setdefault(sym, {"name": "", "listing_date": "", "industry_code": "", "industry_name": ""})
                    entry["industry_code"] = str(r.get("industry_code") or "")
                    entry["industry_name"] = str(r.get("industry_name") or "")
            except Exception as e:
                app.logger.warning(f"Failed to load industry csv {ind_path}: {e}")
        self._symbols_meta = meta

    def _resolve_prediction_pool(
        self, market: str, pred_date: str | None = None
    ) -> tuple[str, str, Path | None, list[str]]:
        pool_name = prediction_pool_name(market)
        pools_dir = getattr(self, "prediction_pools_dir", "")
        if not pool_name or not pools_dir:
            return pool_name or "", "", None, []
        resolved_date, csv_path, available_dates = resolve_prediction_pool_file(
            pools_dir, pool_name, pred_date=pred_date
        )
        return pool_name, resolved_date, csv_path, available_dates

    def _read_prediction_csv_cached(self, csv_path: Path) -> list[dict]:
        try:
            stat = csv_path.stat()
            sig = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            return []
        cache = getattr(self, "_prediction_pool_cache", None)
        key = str(csv_path)
        if cache is not None:
            cached = cache.get(key)
            if cached and cached[0] == sig:
                return cached[1]
        rows = read_prediction_pool_csv(csv_path)
        if cache is not None:
            cache[key] = (sig, rows)
        return rows

    def prediction_pool_snapshot(
        self, market: str, pred_date: str | None = None
    ) -> tuple[list[dict], str, dict | None]:
        """Load symbols from a prediction CSV pool in exact file order, joined with metadata."""
        pool_name, resolved_date, csv_path, available_dates = self._resolve_prediction_pool(market, pred_date)
        if csv_path is None:
            meta = {"name": pool_name, "date": "", "available_dates": []} if pool_name else None
            return [], "", meta
        raw_rows = self._read_prediction_csv_cached(csv_path)
        symbols_meta = getattr(self, "_symbols_meta", {}) or {}
        rows: list[dict] = []
        for item in raw_rows:
            sym = item["symbol"]
            meta = symbols_meta.get(sym, {})
            rows.append(
                {
                    "symbol": sym,
                    "name": meta.get("name") or item.get("name", ""),
                    "listing_date": meta.get("listing_date", ""),
                    "industry_code": meta.get("industry_code") or item.get("industry_code", ""),
                    "industry_name": meta.get("industry_name", ""),
                    "pred_order": item["pred_order"],
                    "pred_rank": item["pred_rank"],
                    "pred_score": item["pred_score"],
                    "pred_action": item["pred_action"],
                }
            )
        pool_meta = {
            "name": pool_name,
            "date": resolved_date,
            "available_dates": available_dates,
        }
        return rows, resolved_date, pool_meta

    def _read_instruments(self, market: str, pred_date: str | None = None) -> list[dict]:
        """Return members of the pool's latest available snapshot."""
        rows, _ = (
            self.instrument_snapshot(market, pred_date=pred_date)
            if pred_date
            else self.instrument_snapshot(market)
        )
        return rows

    def _instrument_path(self, market: str, pred_date: str | None = None) -> Path:
        if is_prediction_pool(market):
            _, _, csv_path, _ = self._resolve_prediction_pool(market, pred_date)
            if csv_path is not None:
                return csv_path
            base = getattr(self, "prediction_pools_dir", "") or self.provider_uri
            return Path(base) / f"__missing__{market}"
        if market == "indices" and self.region == "cn":
            catalog = benchmark_catalog_path(self.symbols_path, self.region)
            if catalog.is_file():
                return catalog
        return Path(self.provider_uri) / "instruments" / f"{market}.txt"

    def instrument_snapshot(self, market: str, pred_date: str | None = None) -> tuple[list[dict], str]:
        """Resolve membership against the pool's coverage, not the price calendar.

        Index membership files may be updated later than daily prices. Their
        maximum interval end is the last known membership snapshot, not a mass
        removal date. Keep only intervals covering that snapshot and de-duplicate
        symbols with multiple intervals. Never include future membership.
        """
        if is_prediction_pool(market):
            rows, date, _ = self.prediction_pool_snapshot(market, pred_date=pred_date)
            return rows, date
        inst_path = self._instrument_path(market)
        if inst_path.suffix == ".csv":
            # The benchmark catalog lists the indices themselves and has no snapshot date.
            return read_benchmark_instruments(inst_path), ""
        if not inst_path.is_file():
            return [], ""
        _, last_date = self.data_range
        intervals: list[tuple[str, str, str]] = []
        with open(inst_path, encoding="utf-8") as f:
            for ln in f:
                parts = ln.strip().split("\t")
                if not parts[0]:
                    continue
                sym = parts[0]
                start = parts[1] if len(parts) > 1 else ""
                end = parts[2] if len(parts) > 2 else ""
                if last_date and start and start > last_date:
                    continue
                intervals.append((sym, start, end))
        if not intervals:
            return [], ""
        coverage_end = max(end or last_date for _, _, end in intervals)
        snapshot_date = min(last_date, coverage_end) if last_date and coverage_end else last_date or coverage_end
        rows: dict[str, dict] = {}
        for sym, start, end in intervals:
            if snapshot_date and ((start and start > snapshot_date) or (end and end < snapshot_date)):
                continue
            meta = self._symbols_meta.get(sym, {})
            rows[sym] = {
                "symbol": sym,
                "name": meta.get("name", ""),
                "listing_date": meta.get("listing_date", "") or start,
                "industry_code": meta.get("industry_code", ""),
                "industry_name": meta.get("industry_name", ""),
            }
        return list(rows.values()), snapshot_date

    # Snapshot columns shown in the market-snapshot table. Keys are display
    # aliases; expressions are resolved from config ohlcv_fields/tech_fields at
    # runtime — never hardcoded here. Missing aliases are skipped.
    SNAPSHOT_ALIASES = [
        "open", "close", "high", "low", "pct_chg",
        "volume", "amount", "turnover",
        "pe", "pb", "dv_ratio", "dv_ttm",
    ]

    @property
    def screening_fields(self) -> dict[str, str]:
        """The same configured OHLC and indicators exposed by the chart."""
        return {**self.tech_fields, **self.ohlcv_fields}

    @property
    def chip_screening_fields(self) -> list[str]:
        from rdagent.log.server.screening import chip_screening_fields

        return chip_screening_fields(getattr(self, "chips", {}))

    def market_snapshot(
        self, market: str, date: str, screening: bool = False, pred_date: str | None = None
    ) -> list[dict]:
        """Latest-day (or given date) snapshot for all symbols in a market.

        Resolves each alias's Qlib expression from config ohlcv_fields/tech_fields,
        batch-queries D.features for all instruments on `date`, then joins with
        _symbols_meta (name/industry). Unit conversions live in config expressions.
        """
        inst = self._read_instruments(market, pred_date=pred_date) if pred_date else self._read_instruments(market)
        if not inst:
            return []
        symbols = [r["symbol"] for r in inst]
        # Build {alias: expr} from config. ohlcv_fields takes precedence, then tech_fields.
        cfg = self.screening_fields
        alias_to_expr: dict[str, str] = {}
        for alias in (cfg if screening else self.SNAPSHOT_ALIASES):
            expr = cfg.get(alias)
            if expr:
                alias_to_expr[alias] = expr
        if not alias_to_expr:
            return []
        exprs = list(dict.fromkeys(alias_to_expr.values()))
        df = self.query(symbols, exprs, date, date)
        if df.empty:
            return []
        # df index: (date, instrument). Slice to given date and reset.
        try:
            df = df.xs(date, level=0) if date in df.index.get_level_values(0) else df
        except KeyError:
            pass
        df = df.reset_index() if df.index.names and "instrument" in (df.index.names or []) else df
        # Map each expression to its aliases, including aliases sharing a field.
        meta_by_sym = {r["symbol"]: r for r in inst}
        out: list[dict] = []
        for _, r in df.iterrows():
            sym = r.get("instrument")
            if not sym:
                continue
            meta = meta_by_sym.get(sym, {})
            row: dict = {
                "symbol": sym,
                "name": meta.get("name", ""),
                "industry_code": meta.get("industry_code", ""),
                "industry_name": meta.get("industry_name", ""),
            }
            for alias, expr in alias_to_expr.items():
                row[alias] = _num(r.get(expr))
            for pred_key in ("pred_order", "pred_rank", "pred_score", "pred_action"):
                if pred_key in meta:
                    row[pred_key] = meta[pred_key]
            out.append(row)
        if is_prediction_pool(market):
            out.sort(key=lambda item: (item.get("pred_order") is None, item.get("pred_order") or 0))
        return out

    def screened_snapshot(
        self,
        market: str,
        date: str,
        adjustment: str,
        refresh: bool = False,
        pred_date: str | None = None,
    ) -> list[dict]:
        def revision(path):
            try:
                stat = path.stat()
                return stat.st_ino, stat.st_size, stat.st_mtime_ns
            except FileNotFoundError:
                return None

        root = Path(self.provider_uri)
        inst_path = self._instrument_path(market, pred_date=pred_date) if pred_date else self._instrument_path(market)
        key = (
            market,
            pred_date or "",
            date,
            adjustment,
            revision(root / "calendars/day.txt"),
            str(inst_path),
            revision(inst_path),
        )

        def compute():
            rows = (
                self.market_snapshot(market, date, screening=True, pred_date=pred_date)
                if pred_date
                else self.market_snapshot(market, date, screening=True)
            )
            metrics = self.screening_metrics([row["symbol"] for row in rows], date, adjustment)
            chip_metrics = self.chip_snapshot_metrics([row["symbol"] for row in rows], date, adjustment)
            for row in rows:
                row.update(metrics.get(row["symbol"], {}))
                row.update(chip_metrics.get(row["symbol"], {}))
            return rows

        return self._screening_cache.get(key, compute, refresh=refresh)

    def chip_snapshot_metrics(self, symbols: list[str], date: str, adjustment: str) -> dict[str, dict]:
        from rdagent.log.server.screening import CHIP_COST_FIELDS, chip_cost_metrics

        prices = {key: expr for key, expr in getattr(self, "chips", {}).get("price_fields", {}).items()
                  if key in CHIP_COST_FIELDS and expr}
        close = self.ohlcv_fields.get("close")
        if not symbols or not prices or not close:
            return {}
        # Only the selected day needs cost data; do not expand the MA history query.
        expressions = list(dict.fromkeys([close, *prices.values(), "$factor"] +
                                        (["$factor*$adjclose/$close"] if adjustment == "hfq" else [])))
        frame = self.query(symbols, expressions, date, date)
        if frame.empty:
            return {}
        frame, _ = self.adjust_prices(frame, adjustment, [close])
        frame, _ = self.adjust_chip_prices(frame, adjustment, prices)
        return {symbol: chip_cost_metrics(row[close], {key: row[expr] for key, expr in prices.items()})
                for (_, symbol), row in frame.iterrows()}

    def screening_metrics(self, symbols: list[str], date: str, adjustment: str) -> dict[str, dict]:
        from rdagent.log.server.screening import SCREENING_HISTORY_DAYS, historical_screening_metrics

        if not symbols:
            return {}
        fields = {}
        if self.ohlcv_fields.get("close"):
            fields["close"] = self.ohlcv_fields["close"]
        if self.tech_fields.get("volume"):
            fields["volume"] = self.tech_fields["volume"]
        elif self.ohlcv_fields.get("volume"):
            fields["volume"] = self.ohlcv_fields["volume"]
        winner = getattr(self, "chips", {}).get("rate_fields", {}).get("winner_rate")
        if winner:
            fields["winner_rate"] = winner
        if not fields:
            return {}
        expressions = list(dict.fromkeys(fields.values()))
        helper = {"qfq": "$factor", "hfq": "$factor*$adjclose/$close"}.get(adjustment)
        if "close" in fields and helper and helper not in expressions:
            expressions.append(helper)
        calendar_path = Path(self.provider_uri) / "calendars" / "day.txt"
        trading_dates = sorted(day.strip() for day in calendar_path.read_text().splitlines() if day.strip() and day.strip() <= date)
        if not trading_dates:
            return {}
        start = trading_dates[-SCREENING_HISTORY_DAYS:][0]
        history = self.query(symbols, expressions, start, date)
        if history.empty:
            return {}
        if "close" in fields:
            history, _ = self.adjust_prices(history, adjustment, [fields["close"]])
        history = pd.DataFrame({alias: history[expression] for alias, expression in fields.items()}, index=history.index)
        return historical_screening_metrics(history, date, calendar=trading_dates)

    def _parse_date(self, s: str) -> str:
        return pd.Timestamp(s).strftime("%Y-%m-%d")

    def latest_price_anchors(self, instruments: list[str]) -> dict[str, dict]:
        """Latest valid factor per symbol, independent of the requested window."""
        first, last = self.data_range
        missing = [symbol for symbol in instruments if (symbol, last) not in self._price_anchor_cache]
        if missing:
            history = self.query(missing, ["$factor"], first, last)
            if history.empty:
                raise ValueError(f"No adjustment factor available for {', '.join(missing)}")
            for symbol in missing:
                try:
                    factors = history.xs(symbol, level="instrument")["$factor"].sort_index()
                except KeyError as error:
                    raise ValueError(f"No adjustment factor available for {symbol}") from error
                factors = factors[factors.notna() & (factors > 0) & (factors < float("inf"))]
                if factors.empty:
                    raise ValueError(f"No valid adjustment factor available for {symbol}")
                self._price_anchor_cache[(symbol, last)] = {
                    "date": pd.Timestamp(factors.index[-1]).strftime("%Y-%m-%d"),
                    "factor": float(factors.iloc[-1]),
                }
        return {symbol: self._price_anchor_cache[(symbol, last)] for symbol in instruments}

    def adjust_prices(self, df: pd.DataFrame, mode: str, price_expressions: list[str]) -> tuple[pd.DataFrame, dict]:
        """Convert configured nominal OHLC exactly once; other fields stay intact."""
        if mode == "none":
            return df, {}
        anchors = {}
        if mode == "qfq":
            instruments = df.index.get_level_values("instrument")
            anchors = self.latest_price_anchors(list(instruments.unique()))
            latest = pd.Series([anchors[symbol]["factor"] for symbol in instruments], index=df.index)
            multiplier = df["$factor"] / latest
        else:
            # Stored close = nominal * factor; adjclose is unnormalized hfq.
            multiplier = df["$factor*$adjclose/$close"]
        valid_price = df[price_expressions].notna().any(axis=1)
        valid_factor = multiplier.notna() & (multiplier > 0) & (multiplier < float("inf"))
        if (valid_price & ~valid_factor).any():
            raise ValueError("Missing or invalid price adjustment factor")
        df = df.copy()
        for expression in set(price_expressions):
            df[expression] = df[expression] * multiplier
        return df, anchors

    def adjust_chip_prices(self, df: pd.DataFrame, mode: str, fields: dict) -> tuple[pd.DataFrame, dict]:
        """Convert chip cost prices to ``mode`` (``qfq`` / ``hfq`` / ``none``), never rates."""
        expressions = list(set(fields.values()))
        if not expressions or not df[expressions].notna().any().any():
            return df, {}
        stored_mode = getattr(self, "chips", {}).get("price_adjustment", "qfq")
        if stored_mode == "none":
            return self.adjust_prices(df, mode, expressions)
        instruments = df.index.get_level_values("instrument")
        anchors = self.latest_price_anchors(list(instruments.unique()))
        if mode == "qfq":
            return df, anchors
        latest = pd.Series([anchors[symbol]["factor"] for symbol in instruments], index=df.index)
        multiplier = latest / df["$factor"]
        if mode == "hfq":
            multiplier = multiplier * df["$factor*$adjclose/$close"]
        valid_price = df[expressions].notna().any(axis=1)
        valid_factor = multiplier.notna() & (multiplier > 0) & (multiplier < float("inf"))
        if (valid_price & ~valid_factor).any():
            raise ValueError("Missing or invalid chip price adjustment factor")
        df = df.copy()
        for expression in expressions:
            df[expression] = df[expression] * multiplier
        return df, anchors

    def query(
        self,
        instruments: list[str],
        fields: list[str],
        start: str,
        end: str,
        freq: str = "day",
    ) -> pd.DataFrame:
        df: pd.DataFrame = self.D.features(
            instruments,
            fields,
            start_time=start,
            end_time=end,
            freq=freq,
        )
        if df.empty:
            return df
        df = df.swaplevel().sort_index()
        df.index.names = ["date", "instrument"]
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.map("_".join)
        return df


def _get_provider(region: str) -> QlibDataProvider | None:
    if region in _qlib_failed_regions:
        return None
    with _qlib_lock:
        if region not in _qlib_registry:
            try:
                _qlib_registry[region] = QlibDataProvider(region)
            except Exception as e:
                _qlib_failed_regions[region] = str(e)
                raise
        return _qlib_registry[region]


@app.route("/api/qlib/reload/<region>", methods=["POST"])
def reload_qlib_region(region: str):
    """Manually re-run qlib.init + reload symbols for a region.

    Qlib data on disk may be updated daily; this endpoint drops the cached
    provider and rebuilds it so subsequent queries see the latest data.
    """
    with _qlib_lock:
        _qlib_registry.pop(region, None)
        prev_err = _qlib_failed_regions.pop(region, None)
        try:
            _qlib_registry[region] = QlibDataProvider(region)
        except Exception as e:
            _qlib_failed_regions[region] = str(e)
            import traceback as tb
            return jsonify({
                "status": "error",
                "region": region,
                "error": str(e),
                "trace": tb.format_exc(),
                "previous_error": prev_err,
            }), 500
    provider = _qlib_registry[region]
    start, end = provider.data_range
    app.logger.info(f"Region {region} reloaded (qlib init + symbols cached)")
    return jsonify({
        "status": "success",
        "region": region,
        "data_range": {"start": start, "end": end},
        "symbols_count": len(provider._symbols),
    }), 200


@app.route("/api/symbols/<region>", methods=["GET"])
def get_symbols(region: str):
    """Return cached symbols list for a region (loaded at startup)."""
    provider = _get_provider(region)
    if provider is None:
        err = _qlib_failed_regions.get(region, "unknown error")
        return jsonify({"error": f"Region '{region}' failed to load: {err}"}), 503
    return jsonify(provider._symbols)


@app.route("/api/ohlcv/<region>", methods=["POST"])
def get_ohlcv(region: str):
    """
    Query OHLCV data for a list of instruments over a time range.
    Body: {
      "instruments": ["000001.SZ"],
      "start": "2024-01-01", "end": "2024-12-31",
      "fields": ["$open","$close"],            # optional; empty = ohlcv+tech defaults
      "pit_fields": ["pe","pb","pe_ma60"],      # optional; PIT display keys to fetch
      "adjustment": "qfq"                        # none / qfq / hfq; default from region config
    }
    ohlcv_fields + tech_fields are always queried when `fields` is empty.
    `pit_fields` (point-in-time financial factors) are queried ONLY when
    requested, because the P($$field) operator is not vectorized and slow.
    Columns are renamed from Qlib expression to display key. Response includes
    ohlcv_fields/tech_fields/pit_factors/pit_overlay_fields display keys.
    """
    data = request.get_json(silent=True) or {}
    instruments = data.get("instruments", [])
    start = data.get("start", "2024-01-01")
    end = data.get("end", "2024-12-31")
    fields = data.get("fields", [])
    pit_keys = data.get("pit_fields", [])

    if not instruments:
        return jsonify({"error": "Missing instruments"}), 400
    adjustment = data.get("adjustment")
    # Compatibility for the old checkbox; new clients send an explicit mode.
    if adjustment is None and "adjust" in data:
        if not isinstance(data["adjust"], bool):
            return jsonify({"error": "adjust must be a boolean"}), 400
        adjustment = "hfq" if data["adjust"] else "none"
    if adjustment is not None and adjustment not in ("none", "qfq", "hfq"):
        return jsonify({"error": "adjustment must be none, qfq or hfq"}), 400

    try:
        provider = _get_provider(region)
        if provider is None:
            err = _qlib_failed_regions.get(region, "unknown error")
            return jsonify({"error": f"Region '{region}' failed to load: {err}"}), 503
        adjustment = adjustment or provider.price_adjustment
        use_default_fields = not fields
        if use_default_fields:
            fields = list(provider.ohlcv_fields.values()) + list(provider.tech_fields.values())
        chips = getattr(provider, "chips", {}) if use_default_fields else {}
        chip_prices = chips.get("price_fields", {})
        chip_rates = chips.get("rate_fields", {})
        chip_fields = {**chip_prices, **chip_rates}
        # PIT factors are opt-in per request (slow P() operator). Map requested
        # display keys to their Qlib expressions via pit_factors.
        pit_exprs: list[str] = []
        for k in pit_keys:
            expr = provider.pit_factors.get(k)
            if expr and expr not in fields:
                pit_exprs.append(expr)
        all_fields = list(dict.fromkeys(fields + pit_exprs + list(chip_fields.values())))
        price_expressions = [
            expr for key, expr in provider.ohlcv_fields.items()
            if key in ("open", "high", "low", "close") and expr in all_fields
        ]
        # Explicit low-level expressions bypass display-price conversion.
        applied_adjustment = adjustment if price_expressions else "stored"
        adjustment_field = {"qfq": "$factor", "hfq": "$factor*$adjclose/$close"}.get(applied_adjustment)
        helper_fields = [adjustment_field] if adjustment_field else []
        chip_source_adjustment = chips.get("price_adjustment", "qfq") if chips else None
        if chip_prices:
            if chip_source_adjustment == "none":
                chip_helper = {"qfq": "$factor", "hfq": "$factor*$adjclose/$close"}.get(adjustment)
                if chip_helper:
                    helper_fields.append(chip_helper)
            elif adjustment != "qfq":
                helper_fields.append("$factor")
                if adjustment == "hfq":
                    helper_fields.append("$factor*$adjclose/$close")
        added_helpers = [field for field in dict.fromkeys(helper_fields) if field not in all_fields]
        all_fields.extend(added_helpers)

        df = provider.query(instruments, all_fields, start, end)
        if df.empty:
            return jsonify({"data": [], "adjustment": applied_adjustment, "adjustment_anchors": {}})
        anchors = {}
        if price_expressions:
            df, anchors = provider.adjust_prices(df, adjustment, price_expressions)
        chip_anchors = {}
        if chip_prices:
            df, chip_anchors = provider.adjust_chip_prices(df, adjustment, chip_prices)
        if added_helpers:
            df = df.drop(columns=added_helpers)
        df = df.reset_index()
        # Rename expression columns to display keys (ohlcv + tech + pit).
        rename_map = {}
        for key, expr in {**provider.ohlcv_fields, **provider.tech_fields, **provider.pit_factors, **chip_fields}.items():
            if expr in df.columns:
                rename_map[expr] = key
        if rename_map:
            df = df.rename(columns=rename_map)
        # Drop suspended days: close NaN or volume == 0 (use display keys).
        if "close" in df.columns:
            df = df[df["close"].notna()]
        if "volume" in df.columns:
            df = df[df["volume"].fillna(0) > 0]
        if df.empty:
            return jsonify({"data": [], "adjustment": applied_adjustment, "adjustment_anchors": anchors})
        # Loss-making stocks: tushare returns NaN for PE/PE_TTM (earnings ≤ 0).
        # Sentinel 99999 so the loss is visible instead of a silent null line.
        # Applies to PE-style columns only (PB/PS stay as-is).
        for col in ("pe", "pe_ma60", "pe_ma120"):
            if col in df.columns:
                df[col] = df[col].fillna(99999)
        df = df.reset_index(drop=True)
        # Ensure date column is plain string for JSON serialization
        if "date" in df.columns:
            df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        # Manually convert NaN to None so jsonify produces valid JSON (null)
        def _clean(v):
            try:
                if pd.isna(v):
                    return None
            except (TypeError, ValueError):
                pass
            return v
        result = {
            "columns": df.columns.tolist(),
            "data": [[_clean(v) for v in row] for row in df.values.tolist()],
            "ohlcv_fields": list(provider.ohlcv_fields.keys()),
            "tech_fields": list(provider.tech_fields.keys()),
            "pit_factors": list(provider.pit_factors.keys()),
            "pit_overlay_fields": list(provider.pit_overlay_fields),
            "adjustment": applied_adjustment,
            "adjustment_anchors": anchors,
            "chips": {
                "price_fields": list(chip_prices),
                "rate_fields": list(chip_rates),
                "default_layers": chips.get("default_layers", []),
                "source_adjustment": chip_source_adjustment,
                "adjustment": adjustment,
                "anchors": chip_anchors,
            },
        }
        return jsonify(result)
    except Exception as e:
        import traceback as tb

        return jsonify({"error": str(e), "trace": tb.format_exc()}), 500


# ---------- End Qlib Data Provider ----------


@app.route("/api/regions", methods=["GET"])
def get_regions():
    """Return available regions and the current default region."""
    from rdagent.core.region_config import get_available_regions, get_default_region

    return jsonify({
        "regions": get_available_regions(),
        "default_region": get_default_region(),
    }), 200


@app.route("/api/markets", methods=["GET"])
def get_markets():
    """List Qlib markets and optionally the explorer's catalog of A-share indices."""
    from rdagent.core.region_config import get_cached_markets, get_explorer_markets

    region = request.args.get("region")
    if not region:
        return jsonify({"error": "region query param required"}), 400
    if region == "cn" and request.args.get("include_indices") == "1":
        markets, labels = get_explorer_markets(region)
        return jsonify({"region": region, "markets": markets, "labels": labels}), 200
    return jsonify({"region": region, "markets": get_cached_markets(region)}), 200


@app.route("/api/benchmarks", methods=["GET"])
def get_benchmarks():
    """Return cached benchmark list for a region (scanned from features dir at startup).

    Benchmark is a single index ticker (e.g. 000300.sh) whose price data lives in
    `qlib_data_path/features/<ticker>/`. Candidates come from a curated list of
    common indices per region, filtered by actual existence in the features dir.
    """
    from rdagent.core.region_config import get_cached_benchmarks

    region = request.args.get("region")
    if not region:
        return jsonify({"error": "region query param required"}), 400
    return jsonify({"region": region, "benchmarks": get_cached_benchmarks(region)}), 200


@app.route("/api/instruments/<region>", methods=["GET"])
def get_instruments(region: str):
    """Return symbols from a market's latest available membership snapshot.

    Query: ?market=csi300 -> reads instruments/csi300.txt and joins metadata.
    Query: ?market=pred:all_valueback[&pred_date=YYYY-MM-DD] -> reads prediction CSV
    in exact file order and returns available prediction dates.
    constituents_date reports the pool's coverage, independently of price data.
    """
    market = request.args.get("market") or "all"
    pred_date, pred_date_valid = _parse_pred_date_param(request.args.get("pred_date"))
    if not pred_date_valid:
        return jsonify({"error": "pred_date must be YYYY-MM-DD"}), 400
    provider = _get_provider(region)
    if provider is None:
        return jsonify({"error": f"Region '{region}' not loaded"}), 503
    if is_prediction_pool(market):
        rows, date, pool_meta = provider.prediction_pool_snapshot(market, pred_date=pred_date)
        return jsonify({
            "region": region,
            "market": market,
            "instruments": rows,
            "constituents_date": date,
            "prediction_pool": pool_meta,
        }), 200
    rows, date = provider.instrument_snapshot(market)
    return jsonify({"region": region, "market": market, "instruments": rows, "constituents_date": date}), 200


@app.route("/api/market_snapshot/<region>", methods=["GET"])
def get_market_snapshot(region: str):
    """Latest-day (or given date) snapshot for all symbols in a market.

    Query: ?market=csi300&date=2026-07-17
    Returns OHLC + pct_chg + turnover_rate_f + volume + amount + name + industry,
    joined with symbols_meta. Used by the Market Snapshot table view.
    """
    market = request.args.get("market") or "all"
    pred_date, pred_date_valid = _parse_pred_date_param(request.args.get("pred_date"))
    if not pred_date_valid:
        return jsonify({"error": "pred_date must be YYYY-MM-DD"}), 400
    provider = _get_provider(region)
    if provider is None:
        return jsonify({"error": f"Region '{region}' not loaded"}), 503
    date = request.args.get("date")
    if not date:
        _, date = provider.data_range
    screening = request.args.get("screening") == "1"
    adjustment = request.args.get("adjustment") or provider.price_adjustment
    if screening and adjustment not in ("none", "qfq", "hfq"):
        return jsonify({"error": "adjustment must be none, qfq or hfq"}), 400
    try:
        date = provider._parse_date(date)
        if screening:
            if pred_date:
                rows = provider.screened_snapshot(
                    market, date, adjustment, refresh=request.args.get("refresh") == "1", pred_date=pred_date
                )
            else:
                rows = provider.screened_snapshot(market, date, adjustment, refresh=request.args.get("refresh") == "1")
        else:
            if pred_date:
                rows = provider.market_snapshot(market, date, pred_date=pred_date)
            else:
                rows = provider.market_snapshot(market, date)
    except Exception as e:
        import traceback as tb
        return jsonify({"error": str(e), "trace": tb.format_exc()}), 500
    # Join prediction scores. Prediction pools (`pred:<name>`) carry their own
    # CSV metadata; regular markets use region config `predictions` mapping with
    # fallback to <PREDICTION_ROOT>/<market>_valueback.
    predictions = None
    if is_prediction_pool(market):
        pool_rows, resolved_pred_date, pool_meta = provider.prediction_pool_snapshot(market, pred_date=pred_date)
        if pool_meta and resolved_pred_date:
            pred_by_sym = {r["symbol"].upper(): r for r in pool_rows}
            joined = 0
            for row in rows:
                p = pred_by_sym.get((row.get("symbol") or "").upper())
                if p:
                    row["pred_order"] = p["pred_order"]
                    row["pred_rank"] = p["pred_rank"]
                    row["pred_score"] = p["pred_score"]
                    row["pred_action"] = p["pred_action"]
                    joined += 1
            predictions = {
                "market": pool_meta["name"],
                "date": resolved_pred_date,
                "total": len(pool_rows),
                "joined": joined,
                "available_dates": pool_meta["available_dates"],
            }
    elif market and market != "all":
        pred = _load_predictions(market, provider.prediction_dirs, as_of=date)
        if pred:
            joined = 0
            for row in rows:
                p = pred["rows"].get((row.get("symbol") or "").upper())
                if p:
                    row["pred_rank"] = p["rank"]
                    row["pred_score"] = p["score"]
                    row["pred_action"] = p["action"]
                    joined += 1
            predictions = {
                "market": market,
                "date": pred["date"],
                "total": len(pred["rows"]),
                "joined": joined,
            }
    return jsonify({
        "region": region, "market": market, "date": date,
        "symbols_count": len(rows), "data": rows,
        "predictions": predictions,
        "screening": screening,
        "indicator_fields": (list(provider.screening_fields)
                             + (["pred_rank", "pred_score"] if predictions else [])) if screening else [],
        "chip_fields": provider.chip_screening_fields if screening else [],
    }), 200


@app.route("/api/region", methods=["POST"])
def set_region():
    """Set the default region (persists to ~/rd-agent/config.json)."""
    data = request.get_json(silent=True) or {}
    region = data.get("region")
    if not region:
        return jsonify({"error": "Missing 'region'"}), 400
    from rdagent.core.region_config import set_default_region

    set_default_region(region)
    return jsonify({"status": "success", "region": region}), 200


@app.route("/api/scenario_info", methods=["GET"])
def get_scenario_info():
    """Return the configured Qlib data split for each scenario.

    Reads from the QLIB_FACTOR_ / QLIB_MODEL_ / QLIB_QUANT_ env-driven settings so the
    frontend can display the real data source instead of a hardcoded description.
    """
    try:
        from rdagent.app.qlib_rd_loop.conf import (  # type: ignore
            FACTOR_PROP_SETTING,
            MODEL_PROP_SETTING,
            QUANT_PROP_SETTING,
        )

        def _split(s):
            return {
                "train_start": s.train_start,
                "train_end": s.train_end,
                "valid_start": s.valid_start,
                "valid_end": s.valid_end,
                "test_start": s.test_start,
                "test_end": s.test_end,
            }

        return jsonify({
            "factor": _split(FACTOR_PROP_SETTING),
            "model": _split(MODEL_PROP_SETTING),
            "quant": _split(QUANT_PROP_SETTING),
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/data_range", methods=["GET"])
def get_data_range():
    """Return the actual data coverage (first/last date) for each available region,
    read from <qlib_data_path>/calendars/day.txt."""
    from rdagent.core.region_config import get_available_regions

    out = {}
    for region in get_available_regions():
        provider = _get_provider(region)
        if provider is None:
            out[region] = {"start": "", "end": "", "error": _qlib_failed_regions.get(region, "unknown")}
        else:
            start, end = provider.data_range
            out[region] = {"start": start, "end": end, "price_adjustment": provider.price_adjustment}
    return jsonify({"regions": out}), 200


@app.route("/", methods=["GET"])
def index():
    # return 'Hello, World!'
    # return {k: [i["tag"] for i in v] for k, v in msgs_for_frontend.items()}
    return send_from_directory(app.static_folder, "index.html")


@app.route("/<path:fn>", methods=["GET"])
def server_static_files(fn):
    return send_from_directory(app.static_folder, _normalize_static_request_path(fn))


def main(port: int = 19899):
    app.config["UI_SERVER_PORT"] = port
    _load_existing_traces(log_folder_path)
    # Preload all regions at startup
    from rdagent.core.region_config import (
        get_available_regions,
        scan_all_benchmarks,
        scan_all_regions,
    )

    markets_cache = scan_all_regions()
    for r, markets in markets_cache.items():
        app.logger.info(f"Region {r} markets scanned: {len(markets)} markets cached")
    benchmarks_cache = scan_all_benchmarks()
    for r, benchmarks in benchmarks_cache.items():
        app.logger.info(f"Region {r} benchmarks scanned: {len(benchmarks)} benchmarks cached")
    for r in get_available_regions():
        try:
            _get_provider(r)
            app.logger.info(f"Region {r} loaded (qlib init + symbols cached)")
        except Exception as e:
            app.logger.warning(f"Region {r} load failed: {e}")
    app.run(debug=False, host="0.0.0.0", port=port)


if __name__ == "__main__":
    typer.run(main)
