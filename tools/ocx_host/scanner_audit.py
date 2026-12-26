"""Read-only Windows process scanner audit.

This module does not change default_process_scanner policy. Uninspectable
processes stay UNKNOWN and are never rewritten as CLEAN.
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from typing import Any, Dict, List


AUDIT_SCRIPT = r"""
$currentSession = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
$rows = @()
Get-CimInstance Win32_Process | ForEach-Object {
  $pidValue = [int]$_.ProcessId
  $name = $_.Name
  $path = $_.ExecutablePath
  $sessionId = $_.SessionId
  $sid = $null
  $sidError = $null
  try {
    $owner = Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid -ErrorAction Stop
    if ($owner -and $owner.Sid) { $sid = [string]$owner.Sid }
  } catch {
    $sidError = $_.Exception.Message
  }
  $mods = $null
  $inspectError = $null
  $inspectClass = 'OK'
  try {
    $mods = @(Get-Process -Id $pidValue -Module -ErrorAction Stop | Select-Object -ExpandProperty ModuleName)
  } catch {
    $inspectError = $_.Exception.Message
    $msg = [string]$inspectError
    if ($msg -match 'Access is denied|액세스가 거부|PermissionDenied|Cannot enumerate the modules|모듈을 열거') { $inspectClass = 'ACCESS_DENIED' }
    elseif ($msg -match 'Cannot find a process|프로세스를 찾을 수 없') { $inspectClass = 'PROCESS_EXITED' }
    else { $inspectClass = 'OTHER_FAILURE' }
  }
  $rows += [pscustomobject]@{
    pid = $pidValue
    name = $name
    path = $path
    session_id = $sessionId
    same_session = ($sessionId -eq $currentSession)
    user_sid = $sid
    sid_error = $sidError
    name_available = -not [string]::IsNullOrWhiteSpace($name)
    path_available = -not [string]::IsNullOrWhiteSpace($path)
    sid_available = -not [string]::IsNullOrWhiteSpace($sid)
    session_available = ($null -ne $sessionId)
    modules_inspected = ($inspectClass -eq 'OK')
    inspect_class = $inspectClass
    inspect_error = $inspectError
    khopenapi_visible = (($mods -join ' ').ToLower().Contains('khopenapi'))
  }
}
[pscustomobject]@{
  current_session_id = $currentSession
  rows = $rows
} | ConvertTo-Json -Compress -Depth 5
"""


def _classify_error(text: str) -> str:
    msg = str(text or "")
    lowered = msg.lower()
    if (
        "access is denied" in lowered
        or "액세스가 거부" in msg
        or "permissiondenied" in lowered
        or "cannot enumerate the modules" in lowered
        or "모듈을 열거" in msg
    ):
        return "ACCESS_DENIED"
    if "cannot find a process" in lowered or "프로세스를 찾을 수 없" in msg:
        return "PROCESS_EXITED"
    return "OTHER_FAILURE"


def run_scanner_audit(timeout_sec: int = 180) -> Dict[str, Any]:
    started = datetime.now().astimezone().isoformat()
    if os.name != "nt":
        return {
            "started_at": started,
            "status": "UNKNOWN",
            "reason": "NON_WINDOWS_UNVERIFIED",
            "policy_changed": False,
        }
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", AUDIT_SCRIPT],
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    ended = datetime.now().astimezone().isoformat()
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return {
            "started_at": started,
            "ended_at": ended,
            "status": "UNKNOWN",
            "reason": "SCAN_FAILED",
            "stderr": (proc.stderr or "")[:500],
            "policy_changed": False,
        }
    data = json.loads(proc.stdout)
    rows: List[Dict[str, Any]] = list(data.get("rows") or [])
    counts = {
        "total_pid_count": len(rows),
        "inspect_success_count": 0,
        "access_denied_count": 0,
        "process_exited_count": 0,
        "other_inspect_failure_count": 0,
        "name_available_count": 0,
        "path_available_count": 0,
        "sid_available_count": 0,
        "session_available_count": 0,
        "same_session_count": 0,
        "same_session_inspect_success_count": 0,
        "same_session_unknown_count": 0,
        "khopenapi_visible_count": 0,
        "module_inspect_possible_count": 0,
    }
    unknown_pids: List[int] = []
    for row in rows:
        if row.get("name_available"):
            counts["name_available_count"] += 1
        if row.get("path_available"):
            counts["path_available_count"] += 1
        if row.get("sid_available"):
            counts["sid_available_count"] += 1
        if row.get("session_available"):
            counts["session_available_count"] += 1
        if row.get("same_session"):
            counts["same_session_count"] += 1
        klass = str(row.get("inspect_class") or "")
        if klass == "OK" and row.get("modules_inspected"):
            counts["inspect_success_count"] += 1
            counts["module_inspect_possible_count"] += 1
            if row.get("same_session"):
                counts["same_session_inspect_success_count"] += 1
        else:
            unknown_pids.append(int(row.get("pid") or 0))
            if row.get("same_session"):
                counts["same_session_unknown_count"] += 1
            if klass == "ACCESS_DENIED":
                counts["access_denied_count"] += 1
            elif klass == "PROCESS_EXITED":
                counts["process_exited_count"] += 1
            else:
                counts["other_inspect_failure_count"] += 1
                if not klass:
                    inferred = _classify_error(str(row.get("inspect_error") or ""))
                    if inferred == "ACCESS_DENIED":
                        counts["access_denied_count"] += 1
                        counts["other_inspect_failure_count"] -= 1
                    elif inferred == "PROCESS_EXITED":
                        counts["process_exited_count"] += 1
                        counts["other_inspect_failure_count"] -= 1
        if row.get("khopenapi_visible"):
            counts["khopenapi_visible_count"] += 1
    status = "UNKNOWN" if unknown_pids else "CLEAN"
    return {
        "started_at": started,
        "ended_at": ended,
        "status": status,
        "current_session_id": data.get("current_session_id"),
        "unknown_pid_count": len(unknown_pids),
        "policy_changed": False,
        "clean_forced": False,
        **counts,
    }
