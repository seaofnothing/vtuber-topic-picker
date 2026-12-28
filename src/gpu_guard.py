"""GPU 显存守卫（占用 >= 50% 自动暂停避让）与 Windows 桌面通知工具。"""

from __future__ import annotations

import subprocess
from typing import Any


def get_gpu_vram_status() -> dict[str, Any]:
    """通过 nvidia-smi 零显存开销查询当前 GPU 显存占用百分比。"""
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"available": False, "name": "N/A", "used_mb": 0, "total_mb": 0, "percent": 0.0}
        first_line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        name = parts[0]
        used_mb = float(parts[1])
        total_mb = float(parts[2])
        percent = round((used_mb / total_mb) * 100.0, 1) if total_mb > 0 else 0.0
        return {
            "available": True,
            "name": name,
            "used_mb": int(used_mb),
            "total_mb": int(total_mb),
            "percent": percent,
        }
    except Exception:
        return {"available": False, "name": "N/A", "used_mb": 0, "total_mb": 0, "percent": 0.0}


def is_gpu_busy(threshold_percent: float = 50.0) -> tuple[bool, dict[str, Any]]:
    """若显存占用率 >= threshold_percent，返回 True（暂停加工以避让游戏或高显存任务）。"""
    status = get_gpu_vram_status()
    if not status["available"]:
        return False, status
    return status["percent"] >= threshold_percent, status


def send_windows_notification(title: str, message: str) -> None:
    """发送原生 Windows 右下角桌面气泡通知（零第三方依赖）。"""
    safe_title = title.replace("'", "''").replace("\n", " ")
    safe_msg = message.replace("'", "''").replace("\n", " ")
    ps_script = f"""
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $notify = New-Object System.Windows.Forms.NotifyIcon
    $notify.Icon = [System.Drawing.SystemIcons]::Information
    $notify.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
    $notify.BalloonTipTitle = '{safe_title}'
    $notify.BalloonTipText = '{safe_msg}'
    $notify.Visible = $true
    $notify.ShowBalloonTip(8000)
    Start-Sleep -Milliseconds 1200
    $notify.Dispose()
    """
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass
