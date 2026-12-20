"""
auth.py — session login: one owner account from the environment
(ADMIN_USERNAME / ADMIN_PASSWORD, so you can never be locked out) plus
staff accounts stored in the `users` table with hashed passwords.

Staff can look around and ring up sales. Everything else is owner-only,
enforced here on the server, not just hidden in the page.
"""

import hmac
import re

import psycopg2.errors
from flask import Blueprint, current_app, jsonify, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from database import execute_query

auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")
users_bp = Blueprint("users", __name__, url_prefix="/api/users")

# Reachable without a session: login, logout, the "am I logged in" check, health.
OPEN_PATHS = {"/api/health", "/api/auth/login", "/api/auth/logout", "/api/auth/me"}


def _json(ok, message, data=None, status=200):
    return jsonify({"success": ok, "message": message, "data": data}), status


def staff_allowed(method, path):
    if path.startswith(("/api/users", "/api/export", "/api/reports")):
        return False
    if method == "GET":
        return True
    return path.startswith("/api/auth/") or (method, path) == ("POST", "/api/sales")


def _authenticate(username, password):
    """Returns (role, user_id, name) or None."""
    if not username or not password:
        return None
    cfg = current_app.config
    # compare_digest on bytes: constant time, and safe for non-ASCII input
    if hmac.compare_digest(username.encode(), cfg["ADMIN_USERNAME"].encode()) & \
            hmac.compare_digest(password.encode(), cfg["ADMIN_PASSWORD"].encode()):
        return "owner", None, username
    rows = execute_query(
        "SELECT id, username, password_hash, role FROM users "
        "WHERE lower(username) = lower(%s) AND is_active", (username,), fetch=True)
    if rows and check_password_hash(rows[0]["password_hash"], password):
        return rows[0]["role"], rows[0]["id"], rows[0]["username"]
    return None


def _client_ip():
    # behind Vercel the real address is the first entry of X-Forwarded-For
    return (request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip() or "unknown")[:64]


@auth_bp.route("/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    username, ip = (data.get("username") or "").strip(), _client_ip()
    recent = execute_query(
        "SELECT COUNT(*) FILTER (WHERE ip = %s) AS by_ip, COUNT(*) FILTER (WHERE lower(username) = lower(%s)) AS by_name "
        "FROM login_attempts WHERE attempted_at > NOW() - INTERVAL '15 minutes'", (ip, username), fetch=True)[0]
    if recent["by_ip"] >= 8 or recent["by_name"] >= 30:  # even the right password waits out the 15 minutes
        return _json(False, "Too many failed attempts. Try again in 15 minutes.", status=429)
    found = _authenticate(username, data.get("password") or "")
    if not found:
        execute_query("INSERT INTO login_attempts (username, ip) VALUES (%s, %s)", (username[:100], ip))
        execute_query("DELETE FROM login_attempts WHERE attempted_at < NOW() - INTERVAL '1 day'")
        return _json(False, "Invalid username or password", status=401)
    execute_query("DELETE FROM login_attempts WHERE ip = %s", (ip,))
    role, uid, name = found
    session.clear()
    session.update(logged_in=True, username=name, role=role, uid=uid)
    session.permanent = True
    return _json(True, "Logged in", {"username": name, "role": role})


@auth_bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return _json(True, "Logged out")


@auth_bp.route("/me", methods=["GET"])
def me():
    """Always 200: the page polls this on load to decide whether to show the login screen."""
    if session.get("logged_in"):
        # sessions made before staff accounts existed belonged to the owner
        return _json(True, "OK", {"authenticated": True, "username": session.get("username"),
                                  "role": session.get("role", "owner")})
    return _json(True, "OK", {"authenticated": False, "username": None, "role": None})


# ── Staff management (owners only — see staff_allowed) ──────────────

@users_bp.route("", methods=["GET"])
def list_users():
    return _json(True, "OK", execute_query(
        "SELECT id, username, role, is_active FROM users ORDER BY lower(username)", fetch=True))


@users_bp.route("", methods=["POST"])
def create_user():
    d = request.get_json(silent=True) or {}
    username, password, role = (d.get("username") or "").strip(), d.get("password") or "", d.get("role", "staff")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,30}", username):
        return _json(False, "Username: 3 to 30 letters, digits, dots, dashes or underscores", status=400)
    if len(password) < 6:
        return _json(False, "Password must be at least 6 characters", status=400)
    if role not in ("owner", "staff"):
        return _json(False, "Role must be owner or staff", status=400)
    if username.lower() == current_app.config["ADMIN_USERNAME"].lower():
        return _json(False, "That username is taken", status=400)
    try:
        execute_query("INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s)",
                      (username, generate_password_hash(password), role))
    except psycopg2.errors.UniqueViolation:
        return _json(False, "That username is taken", status=400)
    return _json(True, "Account created", status=201)


@users_bp.route("/<int:user_id>", methods=["PATCH"])
def update_user(user_id):
    d = request.get_json(silent=True) or {}
    sets, params = [], []
    if d.get("password"):
        if len(d["password"]) < 6:
            return _json(False, "Password must be at least 6 characters", status=400)
        sets.append("password_hash = %s")
        params.append(generate_password_hash(d["password"]))
    if "is_active" in d:
        sets.append("is_active = %s")
        params.append(bool(d["is_active"]))
    if not sets:
        return _json(False, "Nothing to change", status=400)
    if not execute_query(f"UPDATE users SET {', '.join(sets)} WHERE id = %s", (*params, user_id)):
        return _json(False, "User not found", status=404)
    return _json(True, "Account updated")
