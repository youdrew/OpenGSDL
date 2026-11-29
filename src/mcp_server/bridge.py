"""File-polling bridge client (matches FNeuroMapBridge on the UE side).

Protocol (docs/probe_contract.md):
  1. write  <project>/Saved/NeuroMap/nm_request.json.tmp, rename into place
  2. UE editor ticker consumes the request (deletes the file), runs the probe
  3. UE writes nm_response.json (tmp + rename)
  4. we poll for a response whose request_id matches ours

Set NEUROMAP_PROJECT_DIR (or --project) explicitly for a live UE project.
Without a project, OPENGSDL_DATA_DIR stores offline snapshots and logs.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from mcp_server import debuglog

REQUEST_NAME = "nm_request.json"
RESPONSE_NAME = "nm_response.json"
DEFAULT_TIMEOUT = 25.0
# 0.05 s: the editor now ticks its side every 0.1 s, so our response poll is
# no longer the dominant wait; a stat() every 50 ms is free.
POLL_INTERVAL = 0.05


class BridgeError(RuntimeError):
    pass


class BridgeTimeout(BridgeError):
    pass


def default_project_dir():
    value = os.environ.get('NEUROMAP_PROJECT_DIR')
    if value:
        path = Path(value).expanduser().resolve()
        if not any(path.glob('*.uproject')):
            raise BridgeError('NEUROMAP_PROJECT_DIR must contain a .uproject')
        return path
    return Path(os.environ.get('OPENGSDL_DATA_DIR', str(Path.home() / '.opengsdl'))).expanduser().resolve()


class FileBridge:
    def __init__(self, project_dir: Optional[Path] = None,
                 timeout: float = DEFAULT_TIMEOUT):
        self.project_dir = Path(project_dir) if project_dir else default_project_dir()
        self.exchange_dir = (self.project_dir / "Saved" / "NeuroMap" if any(self.project_dir.glob("*.uproject")) else self.project_dir)
        self.timeout = timeout
        debuglog.configure(self.exchange_dir)  # debug panel tails this dir

    # ------------------------------------------------------------------ io

    def request(self, query: Dict[str, Any], region_id: str,
                timeout: Optional[float] = None) -> Dict[str, Any]:
        """Send one probe query, wait for the matching response."""
        if not any(self.project_dir.glob("*.uproject")):
            raise BridgeError("adapter_not_configured: UE; launch with --project <UE project root>")
        self.exchange_dir.mkdir(parents=True, exist_ok=True)
        request_id = uuid.uuid4().hex
        payload = {
            "schema_version": 1,
            "request_id": request_id,
            "region_id": region_id,
            "query": query,
        }
        req_path = self.exchange_dir / REQUEST_NAME
        tmp_path = self.exchange_dir / (REQUEST_NAME + ".tmp")
        payload_txt = json.dumps(payload, ensure_ascii=False)
        tmp_path.write_text(payload_txt, encoding="utf-8")
        os.replace(tmp_path, req_path)  # atomic on same volume

        op = query.get("op", "probe")
        debuglog.log_event("wire_request", tool=str(op),
                           summary=f"{op} -> UE editor ({region_id})", text=payload_txt)

        t0 = time.monotonic()
        resp_path = self.exchange_dir / RESPONSE_NAME
        deadline = time.monotonic() + (timeout or self.timeout)
        while time.monotonic() < deadline:
            data = self._try_read(resp_path)
            if data is not None and data.get("request_id") == request_id:
                if debuglog.enabled():
                    resp_txt = json.dumps(data, ensure_ascii=False)
                    debuglog.log_event(
                        "wire_response", tool=str(op),
                        summary=(f"{op} <- {data.get('status', '?')} "
                                 f"({len(resp_txt)} bytes, "
                                 f"{(time.monotonic() - t0) * 1000.0:.0f} ms)"),
                        text=resp_txt,
                        artifacts=[data["image_path"]] if data.get("image_path") else ())
                return data
            time.sleep(POLL_INTERVAL)

        debuglog.log_event("wire_response", tool=str(op),
                           summary=f"{op} <- TIMEOUT after "
                                   f"{(timeout or self.timeout):.0f}s ({region_id})")

        # clean up an unconsumed request so a late editor doesn't answer stale
        try:
            req_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise BridgeTimeout(
            f"no probe response within {timeout or self.timeout:.0f}s. "
            f"Is the UE editor running with the NeuroMap plugin enabled? "
            f"(exchange dir: {self.exchange_dir}; the editor polls every 0.1s - "
            f"run console command 'NeuroMap.Status' in UE to check). "
            f"If the editor was busy (loading levels, modal dialog), retry once."
        )

    @staticmethod
    def _try_read(path: Path) -> Optional[Dict[str, Any]]:
        try:
            text = path.read_text(encoding="utf-8")
            return json.loads(text)
        except (OSError, json.JSONDecodeError):
            return None  # absent or mid-write; poll again

    # -------------------------------------------------------------- status

    def status(self) -> Dict[str, Any]:
        resp = self.exchange_dir / RESPONSE_NAME
        out: Dict[str, Any] = {
            "project_dir": str(self.project_dir),
            "exchange_dir": str(self.exchange_dir),
            "exchange_dir_exists": self.exchange_dir.is_dir(),
            "pending_request": (self.exchange_dir / REQUEST_NAME).exists(),
        }
        if resp.exists():
            age = time.time() - resp.stat().st_mtime
            out["last_response_age_s"] = round(age, 1)
        return out
