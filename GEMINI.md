# Robotics Execution Platform - Technical Architecture & Operation Manual

## 1. System Overview

The **Robotics Execution Platform** is a dual-arm educational and laboratory automation system designed for **Universal Robots UR3** (via `ur_rtde`) and **Niryo Ned / One** (via `pyniryo`). It provides an end-to-end workflow:
- **Students** write, simulate in 3D, validate, and submit robot programs through a web-based sandbox.
- **Instructors & Robot Managers** inspect queued submissions, simulate trajectories, dispatch physical execution, monitor real-time WebSocket telemetry, and control hardware safety.

---

## 2. Core Architectural Decoupling & Stability

### 2.1 Process-Isolated Simulation Engine (`simulator.py`)
To prevent the application from freezing or locking up when users trigger 3D simulations:
- **Subprocess Isolation**: Simulations run inside an independent external Python subprocess via `run_simulation_isolated()` with an 8-second hard timeout.
- **GIL & Memory Protection**: Trajectory calculation does not block the FastAPI asyncio event loop or hold Python's Global Interpreter Lock (GIL).
- **Socket & Hardware Shield**: In isolated simulation mode, network calls to hardware and real sockets are prohibited, preventing port pollution or interference with physical robot connections.

### 2.2 Non-Blocking Emergency Stop Watchdog (`execution_engine.py`)
- **Subprocess Abort**: When an Emergency Stop is triggered, running worker processes are terminated immediately via `SIGTERM` / `SIGKILL` without waiting.
- **Asynchronous Hardware Halt**: Hardware stop commands (`rtde_c.stopScript()`, `rtde_c.stopL()`, `robot.abort_action()`) are dispatched asynchronously via `asyncio.to_thread` with strict short timeouts (0.4s).
- **Targeted Robot Abort**: The system aborts only the active robot model (UR3 or Niryo), avoiding lengthy socket connection timeouts attempting to reach disconnected or unconfigured secondary arms.
- **Lockout Tracking**: When halted, `is_emergency_halted` prevents any new execution requests until an authorized administrator explicitly resets the emergency state via `/api/emergency-reset`.

### 2.3 Proactive Hardware Safety Guard (`ur_wrapper.py`)
- In `ur_wrapper.py`, every motion command (`movej`, `movel`) checks `check_safety_state()` before and during trajectory execution.
- If the physical robot enters Emergency Stop, Protective Stop, or Safeguard Stop, `ur_wrapper` immediately raises `SafetyViolationError` instead of allowing `ur_rtde` to block indefinitely.

---

## 3. Authentication & Access Management

### 3.1 Portal Routes
- **Student Sandbox**: `http://<server-ip>:8000/`
- **Robot Manager / Instructor Console**: `http://<server-ip>:8000/admin`

### 3.2 Active Directory sign-in (`ad_auth.py`)
Active Directory is the only way to sign in: there are no local passwords, default accounts or self-registration.
The user binds to the domain controller with their own credentials and the role follows the OU of the account:

| Account | Role |
| :--- | :--- |
| In the teachers' OU (`AD_OU_DOCENTI`) | `admin` |
| In the teachers' OU and listed in `AD_SUPERADMINS` | `superadmin` (`permissions: ["*"]`) |
| In the students' OU (`AD_OU_STUDENTI`) | `student` |
| Anywhere else | refused |

Sub-OUs (e.g. one per class) are included. The `users` table only mirrors who has signed in, with their permissions.
Disable or move accounts in Active Directory to revoke access; sessions already open end when the server restarts.

### 3.3 Configuration (`.env`)
Copy `.env.example` to `.env` next to `app.py`, fill it in and restart the server. `.env` is not committed.

| Variable | Meaning |
| :--- | :--- |
| `AD_SERVER` | `ldaps://dc.example.local` (or `ldap://` together with `AD_STARTTLS=true`) |
| `AD_DOMAIN` | DNS name of the domain; users sign in as `name`, `DOMAIN\name` or `name@AD_DOMAIN` |
| `AD_OU_DOCENTI`, `AD_OU_STUDENTI` | Distinguished names of the two OUs |
| `AD_SUPERADMINS` | Comma-separated teacher account names |
| `AD_CA_CERT` | CA certificate (PEM) when the domain controller uses an internal CA |
| `AD_TIMEOUT` | Seconds to wait for the server (default 5) |
| `AD_TLS_VERIFY`, `AD_ALLOW_INSECURE` | Troubleshooting only: they remove password protection |

---

## 4. Role-Based Access Control (RBAC)

Teachers get all the permissions below at their first sign-in. A superadmin can change them in the console under
**Users & Students** &rarr; **Admin accounts & permissions**; the change applies immediately and is kept.

### 4.1 Granular Permissions Matrix

| Permission Key | Privilege Name | Description |
| :--- | :--- | :--- |
| `can_execute` | **Execute Submissions** | Approve and launch queued student programs on the physical robot arm. |
| `can_emergency_stop` | **Emergency Halt & Reset** | Trigger hardware emergency stop and reset emergency software lockouts. |
| `can_edit_config` | **Robot Configuration** | Switch active robot model (UR3 / Niryo) and update robot network IP addresses. |
| `can_manage_examples` | **Manage Examples** | Upload, edit, and delete shared code examples and templates for students. |
| `can_direct_send` | **Direct Code Dispatch** | Directly execute custom Python code from the Code Studio without student queuing. |

### 4.2 Trusted Students
A superadmin can promote a student who has signed in (**Students** &rarr; **Make Admin**). The student gets a limited
set of permissions until revoked.

---

## 5. Quickstart Guide

### 5.1 Starting the Application (macOS & Linux)
```bash
# Using the startup script (auto-detects virtual environment and local IP)
sh run.sh

# With hot-reloading for development
sh run.sh --reload
```

### 5.2 Starting on Windows
```cmd
run.bat
```
or via PowerShell:
```powershell
.\run.ps1
```

### 5.3 Raspberry Pi Deployment
```bash
chmod +x setup_rpi.sh
./setup_rpi.sh
```

---

## 6. Key API Endpoints

### Authentication & Authorization
- `POST /api/auth/login`: Signs in an Active Directory user (401 wrong credentials, 403 not in an allowed OU, 503 server unreachable or not configured).
- `GET /api/auth/me`: Returns current user identity, role, and permission array.
- `POST /api/auth/logout`: Invalidates the caller's session token.

### Superadmin Management
- `GET /api/admin/users`: Users who have signed in at least once (teachers).
- `GET /api/admin/admins`: Lists all administrators and their permissions (`superadmin` required).
- `PUT /api/admin/users/{user_id}/permissions`: Updates the permissions of a teacher or trusted student (`superadmin` required).
- `POST /api/admin/users/{user_id}/trusted`: Promotes or demotes a trusted student (`superadmin` required).

### Safety & Hardware Execution
- `POST /api/submissions/{sub_id}/approve`: Validates `can_execute` and dispatches program to the active robot arm.
- `POST /api/abort`: Triggers immediate emergency halt on the active robot arm.
- `POST /api/emergency-reset`: Clears the emergency stop software lockout (`can_emergency_stop` required).
- `POST /api/config`: Updates active robot model and hardware IP addresses (`can_edit_config` required).
- `POST /api/simulate`: Runs process-isolated 3D simulation with trajectory collision detection.
- `POST /api/check-syntax`: Static code inspection verifying safety boundaries and disallowed libraries.
