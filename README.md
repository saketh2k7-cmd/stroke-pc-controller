# Phone Xbox 360 + Gyro Controller

Turn your smartphone into a real **Xbox 360 wireless controller** for Windows PC over Wi-Fi — complete with analog sticks, triggers, bumpers, ABXY, D-Pad, View/Menu/Xbox buttons, controller rumble vibration, and smooth landscape gyro aiming.

---

## Features

- **Native Xbox 360 Controller (XInput)** via ViGEmBus (`vgamepad`) — Windows and games recognize a real **Controller (Xbox 360 For Windows)**.
- **Smooth Landscape Gyro Aiming** mapped to the Right Stick (`RS`):
  - **One Euro Filter** + radial tremor deadzone (`DEADZONE`) + stick anti-deadzone to clear in-game stick deadzones smoothly.
  - **World-space yaw** (gravity-aligned) + orientation-aware pitch so holding the phone in **Landscape** works naturally at any tilt angle.
- **Full Xbox 360 Layout**:
  - `LS` & `RS` analog thumbsticks + `L3` / `R3`
  - `LT`, `LB`, `RB`, `RT` triggers & bumpers
  - `A`, `B`, `X`, `Y` face buttons & slidable 8-way `D-Pad`
  - `View` (`⧉`), `Xbox`, `Menu` (`☰`)
- **In-Browser Controls (No App Install Needed)**:
  - `GYRO: OFF / ON` toggle
  - `Sens` multiplier slider (`0.2x – 2.5x`)
  - `AUTO / SCR / RAW` gyro axis mode switcher
  - `INV Y` vertical invert toggle
  - Fullscreen Landscape lock (`⛶`)
  - Phone vibration on Xbox controller rumble

---

## Requirements

- **Windows 10 / 11**
- **Python 3.10+**
- **ViGEmBus Driver** (bundled with `vgamepad` or from [ViGEmBus Releases](https://github.com/nefarius/ViGEmBus/releases))
- Phone and PC on the **same Wi-Fi network**

---

## Setup Instructions

### 1. Clone the repository
```bash
git clone https://github.com/saketh2k7-cmd/stroke-pc-controller.git
cd stroke-pc-controller
```

### 2. Install Python dependencies
```bash
pip install -r requirements.txt
```
> **Note:** On Windows, `vgamepad` may prompt you to install the **ViGEmBus** driver during installation. Accept the UAC prompt to install it.

If you skipped driver installation or get `VIGEM_ERROR_BUS_NOT_FOUND`, run:
```bash
python gyro_controller.py --install-driver
```

---

## How to Use

1. **Start the server on your PC:**
   ```bash
   python gyro_controller.py
   ```
   The terminal will print a local HTTPS URL like:
   ```
   https://192.168.1.42:8443
   ```

2. **Open the URL on your phone's browser** (Chrome on Android or Safari on iOS):
   - You will see a certificate warning because the server generates a self-signed local HTTPS certificate (`gyro_cert.pem` / `gyro_key.pem`) required for mobile motion sensors.
   - Tap **Advanced → Proceed** (or **Show Details → Visit this website** on iOS).

3. **Connect & Play:**
   - Tap **Connect Xbox 360 Controller** (and allow Motion & Orientation access if prompted on iOS).
   - Rotate your phone horizontally into **Landscape** (or tap **`⛶`** in the top bar for fullscreen landscape).
   - Tap **`GYRO: OFF`** to toggle **`GYRO: ON`** whenever you want gyro aiming active.

4. **Verify in Windows (Optional):**
   - Press `Win + R`, type `joy.cpl`, and press Enter — you should see **Controller (Xbox 360 For Windows)**.

---

## Gyro Tuning & Troubleshooting

You can tune defaults at the top of [`gyro_controller.py`](gyro_controller.py):

| Setting | Default | Description |
| --- | --- | --- |
| `GYRO_MAX_DEG_S` | `110.0` | Angular speed (`deg/s`) at `1.0x` that hits full Right Stick deflection (`1.0`). Lower = faster turning. |
| `DEADZONE` | `1.0` | `deg/s` threshold to block resting hand tremor. |
| `SMOOTHING` | `0.65` | `0.0` = raw, `0.95` = heavy low-speed smoothing (One Euro Filter). |
| `STICK_ANTI_DEADZONE` | `0.14` | Minimum Right Stick output when moving gyro, clearing typical in-game inner deadzones. |

- **Landscape gyro axes feel swapped on your browser?** Tap **`AUTO`** in the phone's top HUD to switch to **`SCR`** (for browsers that pre-rotate `rotationRate` in landscape) or **`RAW`**.
- **Vertical tilt feels inverted?** Tap **`INV Y`** in the top HUD.
- **Phone can't reach the PC?** Make sure both devices are on the same Wi-Fi (not Guest isolation) and allow Python through Windows Defender Firewall for TCP port `8443`.
