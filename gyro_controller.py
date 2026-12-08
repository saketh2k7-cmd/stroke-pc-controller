import asyncio
import datetime
import importlib.util
import json
import math
import os
import pathlib
import socket
import ssl
import subprocess
import sys
import time
from aiohttp import web
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

# --- CONFIGURATION ---
PORT = 8443
DEADZONE = 1.0              # deg/s radial threshold to filter resting hand tremors
SMOOTHING = 0.65            # 0.0 = raw/instant, 0.95 = heavy low-speed smoothing
GYRO_MAX_DEG_S = 110.0      # deg/s at 1.0x sensitivity that reaches full Right Stick (1.0)
STICK_ANTI_DEADZONE = 0.14  # Bypasses typical in-game right-stick inner deadzone
GYRO_CURVE = 1.15           # 1.0 = linear, >1.0 = finer micro-aim precision
LS_DEADZONE = 0.08          # Left stick radial deadzone
RS_DEADZONE = 0.08          # Right stick radial deadzone


def find_vigembus_msi() -> pathlib.Path | None:
    """Locate the ViGEmBus MSI bundled with vgamepad, if available."""
    spec = importlib.util.find_spec("vgamepad")
    if not spec or not spec.origin:
        return None
    msi = pathlib.Path(spec.origin).parent / "win" / "vigem" / "install" / "x64" / "ViGEmBusSetup_x64.msi"
    return msi if msi.exists() else None


def create_vx360_gamepad():
    """Import vgamepad and create a virtual Xbox 360 controller via ViGEmBus."""
    try:
        import vgamepad as vg  # noqa: PLC0415
    except Exception as exc:
        msi = find_vigembus_msi()
        hint = (
            f"\nRun this command (or double-click the installer) to install/repair the ViGEmBus driver:\n"
            f'  msiexec /i "{msi}"\n'
            if msi
            else "\nInstall ViGEmBus (https://github.com/nefarius/ViGEmBus/releases) and `pip install vgamepad`.\n"
        )
        raise RuntimeError(f"Could not initialize virtual Xbox 360 controller: {exc}{hint}") from exc

    return vg.VX360Gamepad(), vg.XUSB_BUTTON


class XboxController:
    """Manages a persistent virtual Xbox 360 XInput controller."""

    def __init__(self, pad, xusb_button):
        self.pad = pad
        self.buttons = {
            "a": xusb_button.XUSB_GAMEPAD_A,
            "b": xusb_button.XUSB_GAMEPAD_B,
            "x": xusb_button.XUSB_GAMEPAD_X,
            "y": xusb_button.XUSB_GAMEPAD_Y,
            "lb": xusb_button.XUSB_GAMEPAD_LEFT_SHOULDER,
            "rb": xusb_button.XUSB_GAMEPAD_RIGHT_SHOULDER,
            "l3": xusb_button.XUSB_GAMEPAD_LEFT_THUMB,
            "r3": xusb_button.XUSB_GAMEPAD_RIGHT_THUMB,
            "view": xusb_button.XUSB_GAMEPAD_BACK,
            "menu": xusb_button.XUSB_GAMEPAD_START,
            "xbox": xusb_button.XUSB_GAMEPAD_GUIDE,
            "dpad_up": xusb_button.XUSB_GAMEPAD_DPAD_UP,
            "dpad_down": xusb_button.XUSB_GAMEPAD_DPAD_DOWN,
            "dpad_left": xusb_button.XUSB_GAMEPAD_DPAD_LEFT,
            "dpad_right": xusb_button.XUSB_GAMEPAD_DPAD_RIGHT,
        }
        self.held_buttons: dict[str, bool] = {}
        self.rs_manual = (0.0, 0.0)
        self.rs_gyro = (0.0, 0.0)

    def _apply_right_stick(self):
        rx = max(-1.0, min(1.0, self.rs_manual[0] + self.rs_gyro[0]))
        ry = max(-1.0, min(1.0, self.rs_manual[1] + self.rs_gyro[1]))
        self.pad.right_joystick_float(x_value_float=rx, y_value_float=ry)
        self.pad.update()

    def set_left_stick(self, x: float, y: float):
        x = max(-1.0, min(1.0, x))
        y = max(-1.0, min(1.0, y))
        r = math.hypot(x, y)
        if r < LS_DEADZONE:
            x, y = 0.0, 0.0
        elif r > 1.0:
            x, y = x / r, y / r
        # Browser Y is down-positive; Xbox XInput Y is up-positive
        self.pad.left_joystick_float(x_value_float=x, y_value_float=-y)
        self.pad.update()

    def set_right_stick(self, x: float, y: float):
        x = max(-1.0, min(1.0, x))
        y = max(-1.0, min(1.0, y))
        r = math.hypot(x, y)
        if r < RS_DEADZONE:
            x, y = 0.0, 0.0
        elif r > 1.0:
            x, y = x / r, y / r
        self.rs_manual = (x, -y)
        self._apply_right_stick()

    def set_gyro_stick(self, gx: float, gy: float):
        gx = max(-1.0, min(1.0, gx))
        gy = max(-1.0, min(1.0, gy))
        if (gx, gy) == self.rs_gyro:
            return
        self.rs_gyro = (gx, gy)
        self._apply_right_stick()

    def set_button(self, btn: str, down: bool):
        if self.held_buttons.get(btn, False) == down:
            return
        self.held_buttons[btn] = down

        if btn == "lt":
            self.pad.left_trigger_float(1.0 if down else 0.0)
        elif btn == "rt":
            self.pad.right_trigger_float(1.0 if down else 0.0)
        elif btn in self.buttons:
            code = self.buttons[btn]
            self.pad.press_button(code) if down else self.pad.release_button(code)
        else:
            return
        self.pad.update()

    def reset_all(self):
        self.held_buttons.clear()
        self.rs_manual = (0.0, 0.0)
        self.rs_gyro = (0.0, 0.0)
        self.pad.reset()
        self.pad.update()


# --- MOBILE CONTROLLER UI (LANDSCAPE XBOX + GYRO) ---
HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Xbox Gyro Controller</title>
<style>
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100dvh; overflow: hidden;
    background: #0d1016; color: #f0f2f5; font-family: system-ui, -apple-system, sans-serif;
    user-select: none; -webkit-user-select: none; touch-action: none;
  }
  #connectScreen {
    height: 100%; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 18px; padding: 24px; text-align: center;
  }
  #status { font-size: 0.95rem; color: #8b949e; max-width: 320px; }
  #connectBtn {
    width: 80vw; max-width: 320px; padding: 20px; font-size: 1.15rem; font-weight: 700;
    border: none; border-radius: 16px; cursor: pointer; background: #107c10; color: white;
  }
  #controller {
    display: none; flex-direction: column; width: 100%; height: 100%; padding: 6px 10px; gap: 6px;
  }
  #topBar {
    display: flex; align-items: center; justify-content: space-between;
    gap: 8px; flex-shrink: 0; height: 42px;
  }
  .shoulderPair { display: flex; gap: 6px; height: 100%; }
  .shoulderBtn {
    min-width: clamp(50px, 8vw, 76px); height: 100%; border-radius: 10px;
    border: 2px solid #2d333b; background: #1a1f28; color: #e6edf3;
    font-size: 0.8rem; font-weight: 800; cursor: pointer; touch-action: none;
  }
  .shoulderBtn.trigger { border-color: #374151; background: #161b22; }
  .shoulderBtn.pressed { background: #2563eb; border-color: #93c5fd; color: white; }

  #hud {
    display: flex; align-items: center; gap: 6px; flex: 1; justify-content: center;
    background: #141820; border: 1px solid #242a34; border-radius: 10px;
    padding: 4px 8px; height: 100%; min-width: 0;
  }
  #hudDot { width: 8px; height: 8px; border-radius: 50%; background: #3fb950; flex-shrink: 0; }
  #sensWrap {
    display: flex; align-items: center; gap: 4px; font-size: 0.72rem; color: #9ca3af;
    flex: 1; max-width: 145px; min-width: 70px;
  }
  #sensSlider { width: 100%; touch-action: pan-x; accent-color: #107c10; }
  .hudBtn {
    padding: 5px 8px; font-size: 0.72rem; font-weight: 800; border-radius: 7px;
    border: 1px solid #30363d; background: #1f242d; color: #c9d1d9; cursor: pointer;
    white-space: nowrap; flex-shrink: 0;
  }
  #gyroBtn.active { background: #2563eb; border-color: #60a5fa; color: white; }
  #invYBtn.active { background: #6e40c9; border-color: #a371f7; color: white; }

  #mainBody {
    flex: 1; display: grid; grid-template-columns: 1fr auto 1fr;
    align-items: center; gap: 8px; min-height: 0;
  }
  .handSide {
    height: 100%; display: flex; flex-direction: column;
    justify-content: space-evenly; align-items: center; gap: 6px; min-height: 0;
  }
  .upperRow, .lowerRow {
    display: flex; align-items: center; justify-content: center; gap: 14px; width: 100%;
  }

  .stickBase {
    position: relative; width: clamp(92px, 24dvh, 134px); height: clamp(92px, 24dvh, 134px);
    border-radius: 50%; background: radial-gradient(circle, #181c24 55%, #11141a 100%);
    border: 2px solid #30363d; touch-action: none; flex-shrink: 0;
  }
  .stickTag {
    position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
    font-size: 0.7rem; font-weight: 800; color: #3d444d; pointer-events: none;
  }
  .stickKnob {
    position: absolute; left: 50%; top: 50%; width: 42%; height: 42%;
    margin-left: -21%; margin-top: -21%; border-radius: 50%;
    background: #2b323d; border: 2px solid #4b5563; pointer-events: none;
    box-shadow: 0 3px 10px rgba(0, 0, 0, 0.5);
  }
  .stickBase.active .stickKnob { background: #2563eb; border-color: #93c5fd; }

  .clickBtn {
    width: 44px; height: 44px; border-radius: 50%; border: 2px solid #30363d;
    background: #1a1f28; color: #9ca3af; font-size: 0.72rem; font-weight: 800;
    cursor: pointer; touch-action: none; flex-shrink: 0;
  }
  .clickBtn.pressed { background: #2563eb; border-color: #93c5fd; color: white; }

  #dpad {
    position: relative; width: clamp(96px, 24dvh, 128px); height: clamp(96px, 24dvh, 128px);
    touch-action: none; flex-shrink: 0;
  }
  .dpCell {
    position: absolute; width: 34%; height: 34%; background: #1d222b;
    border: 2px solid #30363d; display: flex; align-items: center; justify-content: center;
    font-size: 0.75rem; color: #9ca3af; pointer-events: none;
  }
  .dpCell.pressed { background: #2563eb; border-color: #93c5fd; color: white; }
  #dpUp    { top: 0; left: 33%; border-radius: 8px 8px 2px 2px; }
  #dpDown  { bottom: 0; left: 33%; border-radius: 2px 2px 8px 8px; }
  #dpLeft  { left: 0; top: 33%; border-radius: 8px 2px 2px 8px; }
  #dpRight { right: 0; top: 33%; border-radius: 2px 8px 8px 2px; }
  #dpCenter { top: 33%; left: 33%; border: none; background: #1d222b; }

  #centerCol {
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 12px; padding: 4px;
  }
  .sysBtn {
    width: 42px; height: 34px; border-radius: 10px; border: 1.5px solid #30363d;
    background: #161b22; color: #c9d1d9; font-size: 0.85rem; font-weight: 800;
    cursor: pointer; touch-action: none; display: flex; align-items: center; justify-content: center;
  }
  #xboxBtn {
    width: 48px; height: 48px; border-radius: 50%; border: 2px solid #2ea043;
    background: #132a17; color: #4ade80; font-size: 0.65rem;
  }
  .sysBtn.pressed, #xboxBtn.pressed { background: #2ea043; border-color: #86efac; color: white; }

  #abxy {
    position: relative; width: clamp(114px, 28dvh, 146px); height: clamp(114px, 28dvh, 146px);
    flex-shrink: 0;
  }
  .faceBtn {
    position: absolute; width: 35%; height: 35%; border-radius: 50%;
    border: 2px solid; font-size: 0.95rem; font-weight: 900;
    cursor: pointer; touch-action: none; display: flex; align-items: center; justify-content: center;
    background: #161b22;
  }
  #btnY { top: 0; left: 32.5%; color: #facc15; border-color: #ca8a04; }
  #btnX { left: 0; top: 32.5%; color: #60a5fa; border-color: #2563eb; }
  #btnB { right: 0; top: 32.5%; color: #f87171; border-color: #dc2626; }
  #btnA { bottom: 0; left: 32.5%; color: #4ade80; border-color: #16a34a; }
  #btnY.pressed { background: #ca8a04; color: #0d1016; }
  #btnX.pressed { background: #2563eb; color: white; }
  #btnB.pressed { background: #dc2626; color: white; }
  #btnA.pressed { background: #16a34a; color: white; }

  #portraitHint {
    display: none; text-align: center; font-size: 0.72rem; color: #eab308; padding: 2px 0;
  }
  @media (orientation: portrait) {
    #portraitHint { display: block; }
    #topBar { flex-wrap: wrap; height: auto; }
    #hud { order: -1; flex-basis: 100%; height: 36px; }
    #mainBody { grid-template-columns: 1fr 1fr; grid-template-rows: 1fr auto; }
    #centerCol { grid-column: 1 / -1; flex-direction: row; }
  }
</style>
</head>
<body>
  <div id="connectScreen">
    <div id="status">Tap Connect, then hold your phone horizontally in Landscape</div>
    <button id="connectBtn">Connect Xbox 360 Controller</button>
  </div>

  <div id="controller">
    <div id="portraitHint">Rotate phone to Landscape (or tap &#9974;) for full controller grip</div>
    <div id="topBar">
      <div class="shoulderPair">
        <button class="shoulderBtn trigger" data-btn="lt">LT</button>
        <button class="shoulderBtn" data-btn="lb">LB</button>
      </div>

      <div id="hud">
        <span id="hudDot" title="Xbox 360 Controller Connected"></span>
        <div id="sensWrap">
          <span><strong id="sensVal">1.0</strong>x</span>
          <input id="sensSlider" type="range" min="0.2" max="2.5" step="0.05" value="1.0">
        </div>
        <button id="axisBtn" class="hudBtn" title="Gyro Axis Mode">AUTO</button>
        <button id="invYBtn" class="hudBtn">INV Y</button>
        <button id="gyroBtn" class="hudBtn">GYRO: OFF</button>
        <button id="fsBtn" class="hudBtn" title="Fullscreen Landscape">&#9974;</button>
      </div>

      <div class="shoulderPair">
        <button class="shoulderBtn" data-btn="rb">RB</button>
        <button class="shoulderBtn trigger" data-btn="rt">RT</button>
      </div>
    </div>

    <div id="mainBody">
      <div class="handSide">
        <div class="upperRow">
          <div id="lsBase" class="stickBase">
            <span class="stickTag">LS</span>
            <div id="lsKnob" class="stickKnob"></div>
          </div>
        </div>
        <div class="lowerRow">
          <div id="dpad">
            <div id="dpUp" class="dpCell">&#9650;</div>
            <div id="dpLeft" class="dpCell">&#9664;</div>
            <div id="dpCenter" class="dpCell"></div>
            <div id="dpRight" class="dpCell">&#9654;</div>
            <div id="dpDown" class="dpCell">&#9660;</div>
          </div>
          <button class="clickBtn" data-btn="l3">L3</button>
        </div>
      </div>

      <div id="centerCol">
        <button class="sysBtn" data-btn="view" title="View">&#10697;</button>
        <button id="xboxBtn" class="sysBtn" data-btn="xbox" title="Xbox">XBOX</button>
        <button class="sysBtn" data-btn="menu" title="Menu">&#9776;</button>
      </div>

      <div class="handSide">
        <div class="upperRow">
          <div id="abxy">
            <button id="btnY" class="faceBtn" data-btn="y">Y</button>
            <button id="btnX" class="faceBtn" data-btn="x">X</button>
            <button id="btnB" class="faceBtn" data-btn="b">B</button>
            <button id="btnA" class="faceBtn" data-btn="a">A</button>
          </div>
        </div>
        <div class="lowerRow">
          <button class="clickBtn" data-btn="r3">R3</button>
          <div id="rsBase" class="stickBase">
            <span class="stickTag">RS</span>
            <div id="rsKnob" class="stickKnob"></div>
          </div>
        </div>
      </div>
    </div>
  </div>

<script>
  const connectScreen = document.getElementById("connectScreen");
  const controllerEl = document.getElementById("controller");
  const statusEl = document.getElementById("status");
  const connectBtn = document.getElementById("connectBtn");
  const gyroBtn = document.getElementById("gyroBtn");
  const axisBtn = document.getElementById("axisBtn");
  const invYBtn = document.getElementById("invYBtn");
  const fsBtn = document.getElementById("fsBtn");
  const sensSlider = document.getElementById("sensSlider");
  const sensVal = document.getElementById("sensVal");

  const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent) ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

  let ws = null;
  let gyroActive = false;
  let invertY = false;
  const AXIS_MODES = ["auto", "scr", "raw"];
  let axisIdx = 0;
  let lastMotionTime = null;
  let sensMultiplier = 1.0;
  let grav = null;
  let lastRumbleMs = 0;

  const sendJSON = (obj) => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(obj));
    }
  };

  sensSlider.addEventListener("input", () => {
    sensMultiplier = parseFloat(sensSlider.value);
    sensVal.textContent = sensMultiplier.toFixed(1);
  });

  const setGyro = (enabled) => {
    gyroActive = enabled;
    lastMotionTime = null;
    grav = null;
    if (gyroActive) {
      gyroBtn.classList.add("active");
      gyroBtn.textContent = "GYRO: ON";
    } else {
      gyroBtn.classList.remove("active");
      gyroBtn.textContent = "GYRO: OFF";
      sendJSON({ reset: true });
    }
    if (navigator.vibrate) navigator.vibrate(12);
  };

  gyroBtn.addEventListener("click", () => setGyro(!gyroActive));
  axisBtn.addEventListener("click", () => {
    axisIdx = (axisIdx + 1) % AXIS_MODES.length;
    axisBtn.textContent = AXIS_MODES[axisIdx].toUpperCase();
    lastMotionTime = null;
    grav = null;
    if (gyroActive) sendJSON({ reset: true });
    if (navigator.vibrate) navigator.vibrate(10);
  });
  invYBtn.addEventListener("click", () => {
    invertY = !invertY;
    invYBtn.classList.toggle("active", invertY);
    if (navigator.vibrate) navigator.vibrate(10);
  });
  fsBtn.addEventListener("click", async () => {
    try {
      if (!document.fullscreenElement && document.documentElement.requestFullscreen) {
        await document.documentElement.requestFullscreen();
      }
      if (screen.orientation && screen.orientation.lock) {
        await screen.orientation.lock("landscape");
      }
    } catch (_) {}
  });

  // --- VIRTUAL ANALOG THUMBSTICKS (LS & RS) ---
  const stickCleaners = [];
  const bindStick = (baseEl, knobEl, msgKey) => {
    let pointerId = null;
    let lastX = 0, lastY = 0;

    const sendStick = (nx, ny) => {
      const rx = Math.round(nx * 100) / 100;
      const ry = Math.round(ny * 100) / 100;
      if (rx === lastX && ry === lastY) return;
      lastX = rx; lastY = ry;
      sendJSON({ [msgKey]: [rx, ry] });
    };

    const update = (clientX, clientY) => {
      const rect = baseEl.getBoundingClientRect();
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      const maxR = rect.width * 0.34;
      let dx = clientX - cx;
      let dy = clientY - cy;
      const dist = Math.hypot(dx, dy);
      if (dist > maxR) {
        dx = (dx / dist) * maxR;
        dy = (dy / dist) * maxR;
      }
      knobEl.style.transform = `translate(${dx}px, ${dy}px)`;
      sendStick(dx / maxR, dy / maxR);
    };

    const reset = () => {
      pointerId = null;
      baseEl.classList.remove("active");
      knobEl.style.transform = "translate(0px, 0px)";
      sendStick(0, 0);
    };
    stickCleaners.push(reset);

    baseEl.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      if (pointerId !== null) return;
      pointerId = e.pointerId;
      baseEl.setPointerCapture(e.pointerId);
      baseEl.classList.add("active");
      update(e.clientX, e.clientY);
    });
    baseEl.addEventListener("pointermove", (e) => {
      if (e.pointerId === pointerId) update(e.clientX, e.clientY);
    });
    const end = (e) => { if (e.pointerId === pointerId) reset(); };
    baseEl.addEventListener("pointerup", end);
    baseEl.addEventListener("pointercancel", end);
  };
  bindStick(document.getElementById("lsBase"), document.getElementById("lsKnob"), "ls");
  bindStick(document.getElementById("rsBase"), document.getElementById("rsKnob"), "rs");

  // --- SLIDABLE 8-WAY D-PAD ---
  const dpadEl = document.getElementById("dpad");
  const dpCells = {
    dpad_up: document.getElementById("dpUp"),
    dpad_down: document.getElementById("dpDown"),
    dpad_left: document.getElementById("dpLeft"),
    dpad_right: document.getElementById("dpRight"),
  };
  let dpPointerId = null;
  let dpState = { dpad_up: false, dpad_down: false, dpad_left: false, dpad_right: false };

  const applyDpad = (next) => {
    for (const k of Object.keys(dpState)) {
      if (next[k] !== dpState[k]) {
        dpState[k] = next[k];
        dpCells[k].classList.toggle("pressed", next[k]);
        sendJSON({ xbox_btn: k, down: next[k] });
      }
    }
  };
  const updateDpad = (clientX, clientY) => {
    const rect = dpadEl.getBoundingClientRect();
    const dx = clientX - (rect.left + rect.width / 2);
    const dy = clientY - (rect.top + rect.height / 2);
    const dist = Math.hypot(dx, dy);
    if (dist < rect.width * 0.12) {
      applyDpad({ dpad_up: false, dpad_down: false, dpad_left: false, dpad_right: false });
      return;
    }
    const ux = dx / dist, uy = dy / dist;
    applyDpad({
      dpad_up: uy < -0.38,
      dpad_down: uy > 0.38,
      dpad_left: ux < -0.38,
      dpad_right: ux > 0.38,
    });
  };
  const resetDpad = () => {
    dpPointerId = null;
    applyDpad({ dpad_up: false, dpad_down: false, dpad_left: false, dpad_right: false });
  };
  dpadEl.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    if (dpPointerId !== null) return;
    dpPointerId = e.pointerId;
    dpadEl.setPointerCapture(e.pointerId);
    updateDpad(e.clientX, e.clientY);
  });
  dpadEl.addEventListener("pointermove", (e) => {
    if (e.pointerId === dpPointerId) updateDpad(e.clientX, e.clientY);
  });
  const endDpad = (e) => { if (e.pointerId === dpPointerId) resetDpad(); };
  dpadEl.addEventListener("pointerup", endDpad);
  dpadEl.addEventListener("pointercancel", endDpad);

  // --- ALL XBOX BUTTONS (MULTI-TOUCH) ---
  const btnStates = {};
  document.querySelectorAll("[data-btn]").forEach((el) => {
    const name = el.dataset.btn;
    btnStates[name] = { el, pointerId: null };
    el.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      if (btnStates[name].pointerId !== null) return;
      btnStates[name].pointerId = e.pointerId;
      el.setPointerCapture(e.pointerId);
      el.classList.add("pressed");
      sendJSON({ xbox_btn: name, down: true });
      if (navigator.vibrate) navigator.vibrate(10);
    });
    const rel = (e) => {
      if (btnStates[name].pointerId !== e.pointerId) return;
      btnStates[name].pointerId = null;
      el.classList.remove("pressed");
      sendJSON({ xbox_btn: name, down: false });
    };
    el.addEventListener("pointerup", rel);
    el.addEventListener("pointercancel", rel);
  });

  const releaseAllInputs = () => {
    stickCleaners.forEach((fn) => fn());
    resetDpad();
    for (const [name, st] of Object.entries(btnStates)) {
      if (st.pointerId !== null) {
        st.pointerId = null;
        st.el.classList.remove("pressed");
        sendJSON({ xbox_btn: name, down: false });
      }
    }
  };
  window.addEventListener("blur", releaseAllInputs);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) releaseAllInputs();
  });

  const onOrientationFlip = () => {
    lastMotionTime = null;
    grav = null;
    if (gyroActive) sendJSON({ reset: true });
  };
  window.addEventListener("orientationchange", onOrientationFlip);
  if (screen.orientation) screen.orientation.addEventListener("change", onOrientationFlip);

  const getScreenAngle = () => {
    const raw = (screen.orientation && typeof screen.orientation.angle === "number")
      ? screen.orientation.angle
      : (typeof window.orientation === "number" ? window.orientation : 0);
    const norm = ((raw % 360) + 360) % 360;
    if (norm !== 0) return norm;
    return window.innerWidth > window.innerHeight ? 90 : 0;
  };

  window.addEventListener("devicemotion", (e) => {
    if (!gyroActive || !ws || ws.readyState !== WebSocket.OPEN || !e.rotationRate) return;
    const now = performance.now();
    const dt = lastMotionTime === null ? (1 / 60) : Math.min(Math.max((now - lastMotionTime) / 1000, 0.001), 0.05);
    lastMotionTime = now;

    const alpha = e.rotationRate.alpha || 0;
    const beta = e.rotationRate.beta || 0;
    const gamma = e.rotationRate.gamma || 0;
    const angle = getScreenAngle();

    const ag = e.accelerationIncludingGravity;
    if (ag && ag.x !== null && ag.y !== null && ag.z !== null) {
      const sign = isIOS ? -1 : 1;
      const gx = ag.x * sign, gy = ag.y * sign, gz = ag.z * sign;
      if (grav === null) {
        grav = { x: gx, y: gy, z: gz };
      } else {
        grav.x = 0.85 * grav.x + 0.15 * gx;
        grav.y = 0.85 * grav.y + 0.15 * gy;
        grav.z = 0.85 * grav.z + 0.15 * gz;
      }
    }

    const gMag = grav ? Math.hypot(grav.x, grav.y, grav.z) : 0;
    const isLandscape = (angle === 90 || angle === 270 || window.innerWidth > window.innerHeight);
    const mode = AXIS_MODES[axisIdx];

    let yaw = alpha;
    let pitch = -beta;

    if (mode === "scr") {
      pitch = -beta;
      if (gMag > 1.0) {
        if (angle === 90 && Math.abs(grav.x) > Math.abs(grav.y)) {
          yaw = (beta * (-grav.y) + gamma * grav.x + alpha * grav.z) / gMag;
        } else if (angle === 270 && Math.abs(grav.x) > Math.abs(grav.y)) {
          yaw = (beta * grav.y + gamma * (-grav.x) + alpha * grav.z) / gMag;
        } else {
          yaw = (beta * grav.x + gamma * grav.y + alpha * grav.z) / gMag;
        }
      }
    } else if (mode === "raw") {
      if (gMag > 1.0) {
        yaw = (beta * grav.x + gamma * grav.y + alpha * grav.z) / gMag;
      }
      if (angle === 90) pitch = gamma;
      else if (angle === 270) pitch = -gamma;
      else if (angle === 180) pitch = beta;
      else pitch = -beta;
    } else {
      if (gMag > 1.0) {
        yaw = (beta * grav.x + gamma * grav.y + alpha * grav.z) / gMag;
      }
      if (isLandscape && grav && Math.hypot(grav.x, grav.y) > 2.0) {
        if (Math.abs(grav.x) >= Math.abs(grav.y)) {
          pitch = grav.x >= 0 ? gamma : -gamma;
        } else {
          pitch = grav.y >= 0 ? -beta : beta;
        }
      } else {
        if (angle === 90) pitch = gamma;
        else if (angle === 270) pitch = -gamma;
        else if (angle === 180) pitch = beta;
        else pitch = -beta;
      }
    }

    if (invertY) pitch = -pitch;

    ws.send(JSON.stringify({
      a: yaw,
      b: pitch,
      dt: dt,
      s: sensMultiplier
    }));
  });

  connectBtn.onclick = async () => {
    if (typeof DeviceMotionEvent !== "undefined" && typeof DeviceMotionEvent.requestPermission === "function") {
      const res = await DeviceMotionEvent.requestPermission();
      if (res !== "granted") {
        statusEl.textContent = "Motion permission denied";
        return;
      }
    }

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws`);

    ws.onopen = () => {
      connectScreen.style.display = "none";
      controllerEl.style.display = "flex";
    };
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.rumble && navigator.vibrate) {
          const now = performance.now();
          if (now - lastRumbleMs > 60) {
            lastRumbleMs = now;
            navigator.vibrate(Math.min(80, Math.max(15, Math.round(msg.rumble * 0.25))));
          }
        }
      } catch (_) {}
    };
    ws.onclose = () => {
      releaseAllInputs();
      setGyro(false);
      statusEl.textContent = "Disconnected - tap Connect to reconnect";
      controllerEl.style.display = "none";
      connectScreen.style.display = "flex";
    };
  };
</script>
</body>
</html>
"""


# --- AUTO-GENERATE SELF-SIGNED CERT FOR LOCAL HTTPS ---
def get_ssl_context():
    cert_file, key_file = "gyro_cert.pem", "gyro_key.pem"
    if not (os.path.exists(cert_file) and os.path.exists(key_file)):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "GyroController")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject).issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.datetime.now(datetime.timezone.utc))
            .not_valid_after(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=365))
            .sign(key, hashes.SHA256())
        )
        with open(key_file, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
        with open(cert_file, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))

    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert_file, key_file)
    return ctx


# --- SIGNAL FILTERING & GYRO-TO-STICK MAPPING ---
class OneEuroFilter:
    """Adaptive low-pass filter that suppresses jitter at low speeds with minimal lag."""

    def __init__(self, min_cutoff: float = 1.4, beta: float = 0.02, d_cutoff: float = 1.0):
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self._x_prev: float | None = None
        self._dx_prev: float = 0.0

    def reset(self):
        self._x_prev = None
        self._dx_prev = 0.0

    @staticmethod
    def _alpha(dt: float, cutoff: float) -> float:
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def __call__(self, x: float, dt: float) -> float:
        if dt <= 0.0:
            return x if self._x_prev is None else self._x_prev
        if self._x_prev is None:
            self._x_prev = x
            self._dx_prev = 0.0
            return x

        dx = (x - self._x_prev) / dt
        a_d = self._alpha(dt, self.d_cutoff)
        dx_hat = a_d * dx + (1.0 - a_d) * self._dx_prev

        cutoff = self.min_cutoff + self.beta * abs(dx_hat)
        a = self._alpha(dt, cutoff)
        x_hat = a * x + (1.0 - a) * self._x_prev

        self._x_prev = x_hat
        self._dx_prev = dx_hat
        return x_hat


def make_gyro_filter(smoothing: float) -> OneEuroFilter | None:
    if smoothing <= 0.0:
        return None
    s = min(smoothing, 0.95)
    min_cutoff = max(0.3, 4.0 * (1.0 - s))
    beta = 0.025 * (1.0 - 0.5 * s)
    return OneEuroFilter(min_cutoff=min_cutoff, beta=beta, d_cutoff=1.0)


def apply_radial_deadzone(x: float, y: float, deadzone: float) -> tuple[float, float]:
    """Smoothly zero out small resting tremors without axis-locking."""
    if deadzone <= 0.0:
        return x, y
    mag = math.hypot(x, y)
    if mag <= deadzone:
        return 0.0, 0.0
    scale = (mag - deadzone) / mag
    return x * scale, y * scale


def gyro_to_right_stick(yaw: float, pitch: float, sens_mult: float) -> tuple[float, float]:
    """Convert filtered angular velocity (deg/s) into Xbox Right Stick (-1..1, +Y=UP)."""
    mag = math.hypot(yaw, pitch)
    if mag <= 0.0:
        return 0.0, 0.0
    t = min(1.0, (mag * sens_mult) / GYRO_MAX_DEG_S)
    curved = t ** GYRO_CURVE
    out_mag = STICK_ANTI_DEADZONE + (1.0 - STICK_ANTI_DEADZONE) * curved
    ux = -yaw / mag
    uy = pitch / mag  # +pitch (tilt forward) -> +Y (stick UP)
    return ux * out_mag, uy * out_mag


# --- HTTP & WEBSOCKET HANDLERS ---
async def index_handler(request):
    return web.Response(text=HTML_PAGE, content_type="text/html")


async def ws_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    print("[+] Phone connected to Xbox 360 Controller!")

    xbox: XboxController = request.app["xbox"]
    clients: set = request.app["clients"]
    clients.add(ws)

    filter_x = make_gyro_filter(SMOOTHING)
    filter_y = make_gyro_filter(SMOOTHING)
    last_gyro_time = time.monotonic()

    async def gyro_watchdog():
        while True:
            await asyncio.sleep(0.05)
            if xbox.rs_gyro != (0.0, 0.0) and (time.monotonic() - last_gyro_time) > 0.15:
                if filter_x:
                    filter_x.reset()
                if filter_y:
                    filter_y.reset()
                xbox.set_gyro_stick(0.0, 0.0)

    watchdog_task = asyncio.create_task(gyro_watchdog())

    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
                if not isinstance(data, dict):
                    continue
            except (json.JSONDecodeError, TypeError, ValueError):
                continue

            if "ls" in data and isinstance(data["ls"], (list, tuple)) and len(data["ls"]) == 2:
                try:
                    lx, ly = float(data["ls"][0]), float(data["ls"][1])
                    if math.isfinite(lx) and math.isfinite(ly):
                        xbox.set_left_stick(lx, ly)
                except (TypeError, ValueError):
                    pass
                continue

            if "rs" in data and isinstance(data["rs"], (list, tuple)) and len(data["rs"]) == 2:
                try:
                    rx, ry = float(data["rs"][0]), float(data["rs"][1])
                    if math.isfinite(rx) and math.isfinite(ry):
                        xbox.set_right_stick(rx, ry)
                except (TypeError, ValueError):
                    pass
                continue

            if "xbox_btn" in data:
                xbox.set_button(str(data.get("xbox_btn", "")), bool(data.get("down", False)))
                continue

            now = time.monotonic()
            gap = now - last_gyro_time
            last_gyro_time = now

            if data.get("reset") or gap > 0.25:
                if filter_x:
                    filter_x.reset()
                if filter_y:
                    filter_y.reset()
                xbox.set_gyro_stick(0.0, 0.0)
                if data.get("reset"):
                    continue

            try:
                yaw = float(data.get("a", 0.0))
                pitch = float(data.get("b", 0.0))
                dt = float(data.get("dt", 1.0 / 60.0))
                sens_mult = float(data.get("s", 1.0))
            except (TypeError, ValueError):
                continue

            if not all(math.isfinite(v) for v in (yaw, pitch, dt, sens_mult)):
                continue

            dt = max(0.001, min(dt, 0.05))
            sens_mult = max(0.1, min(sens_mult, 5.0))

            if filter_x is not None:
                yaw = filter_x(yaw, dt)
            if filter_y is not None:
                pitch = filter_y(pitch, dt)

            yaw, pitch = apply_radial_deadzone(yaw, pitch, DEADZONE)
            gx, gy = gyro_to_right_stick(yaw, pitch, sens_mult)
            xbox.set_gyro_stick(gx, gy)
    finally:
        clients.discard(ws)
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass
        xbox.reset_all()

    print("[-] Phone disconnected.")
    return ws


def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def create_app(pad=None, xusb_button=None) -> web.Application:
    if pad is None or xusb_button is None:
        pad, xusb_button = create_vx360_gamepad()

    xbox = XboxController(pad, xusb_button)
    app = web.Application()
    app["xbox"] = xbox
    app["clients"] = set()
    app.router.add_get("/", index_handler)
    app.router.add_get("/ws", ws_handler)

    async def on_startup(app_inst: web.Application):
        loop = asyncio.get_running_loop()

        def on_rumble(client, target, large_motor, small_motor, led_number, user_data):
            strength = max(int(large_motor), int(small_motor))
            if strength <= 0 or loop.is_closed():
                return
            payload = json.dumps({"rumble": strength})
            for ws_client in list(app_inst["clients"]):
                if not ws_client.closed:
                    loop.call_soon_threadsafe(
                        lambda c=ws_client, p=payload: asyncio.create_task(c.send_str(p))
                    )

        try:
            pad.register_notification(on_rumble)
        except Exception:
            pass

    async def on_cleanup(app_inst: web.Application):
        xbox.reset_all()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    if "--install-driver" in sys.argv:
        msi = find_vigembus_msi()
        if msi:
            print(f"Launching ViGEmBus installer: {msi}")
            subprocess.call(["msiexec", "/i", str(msi)])
        else:
            print("ViGEmBus MSI not found. Install vgamepad first.")
        sys.exit(0)

    try:
        app = create_app()
    except RuntimeError as err:
        print(f"\n[ERROR] {err}")
        print("Tip: you can also run `python gyro_controller.py --install-driver` to launch the ViGEmBus installer.\n")
        sys.exit(1)

    ip = get_local_ip()
    print("\n[Xbox 360 Controller Active] Virtual Xbox 360 Controller connected via ViGEmBus!")
    print("1. Make sure your phone and laptop are on the same Wi-Fi.")
    print(f"2. Open this URL on your phone's browser:\n\n   https://{ip}:{PORT}\n")
    print("3. Bypass the 'Your connection is not private' warning (Advanced -> Proceed).")
    print("4. Hold phone in Landscape mode and check joy.cpl or your game for Xbox 360 Controller.\n")

    web.run_app(app, host="0.0.0.0", port=PORT, ssl_context=get_ssl_context(), print=None)
