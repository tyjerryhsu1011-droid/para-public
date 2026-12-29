from __future__ import annotations

import base64
import hashlib
import io
import json
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlparse

import qrcode
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import HTTPException, Request, Response
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.config import ConfigManager
from app.db import Database

SESSION_COOKIE = "para_session"
DEVICE_COOKIE = "para_device"
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 15 * 60
PAIRING_TTL_SECONDS = 180
CHALLENGE_TTL_SECONDS = 120
DEVICE_COOKIE_MAX_AGE = 365 * 24 * 3600
# 本機電腦端放寬為僅手動上鎖，避免掛在後台自動分圖時因閒置被踢出
LOCAL_SESSION_TTL_SECONDS = 30 * 24 * 3600

# 寫入節流間隔：大幅消除每個縮圖/API 請求觸發 SQLite 寫入與 SSD fsync
_SESSION_PERSIST_INTERVAL_SEC = 90.0
_DEVICE_PERSIST_INTERVAL_SEC = 300.0
_SESSION_CLEANUP_INTERVAL_SEC = 600.0
_MAX_CHALLENGES = 128


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SecurityManager:
    def __init__(self, config: ConfigManager, db: Database) -> None:
        self.config = config
        self.db = db
        self.ph = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
        self._pairing: dict[str, Any] | None = None
        self._challenges: dict[str, dict[str, Any]] = {}
        self._challenges_lock = threading.Lock()
        # 純記憶體快取：保護 SSD 壽命並讓認證路徑達亞毫秒零鎖驗證
        self._cache_lock = threading.RLock()
        self._session_cache: dict[str, dict[str, Any]] = {}
        self._device_cache: dict[str, dict[str, Any]] = {}
        self._revoked_device_ids: set[str] = set()
        self._last_session_cleanup_at: float = 0.0

    # ── Client IP 與白名單判斷 ──────────────────────────────────────

    def extract_client_ip(self, request: Request) -> str:
        """從直連或本機 Tailscale Serve 反代安全萃取來源 IP。"""
        direct_ip = (request.client.host if request.client else "").strip().lower()
        if direct_ip in ("127.0.0.1", "::1"):
            xff = request.headers.get("x-forwarded-for", "").strip()
            if xff:
                parts = [p.strip().lower() for p in xff.split(",") if p.strip()]
                if parts:
                    return parts[-1]
        return direct_ip

    def is_local_request(self, request: Request) -> bool:
        ip = self.extract_client_ip(request)
        return ip in self.config.local_self_ips

    def is_https_request(self, request: Request) -> bool:
        xfp = request.headers.get("x-forwarded-proto", "").lower()
        return request.url.scheme == "https" or xfp == "https"

    def get_origin_and_rp(self, request: Request) -> tuple[str, str]:
        host_header = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        scheme = "https" if self.is_https_request(request) else "http"
        if host_header:
            origin = f"{scheme}://{host_header}"
            hostname = urlparse(origin).hostname or ""
            return origin, hostname
        fallback = self.config.get("tailscale_origin", "")
        parsed = urlparse(fallback)
        return fallback, (parsed.hostname or "localhost")

    def can_use_passkey(self, request: Request) -> bool:
        origin, rp_id = self.get_origin_and_rp(request)
        if rp_id == "localhost":
            return True
        if origin.startswith("https://") and rp_id and not rp_id.replace(".", "").isdigit() and ":" not in rp_id:
            return True
        return False

    def enforce_network_boundary(self, request: Request) -> str:
        ip = self.extract_client_ip(request)
        if ip not in self.config.allowed_ips:
            raise HTTPException(status_code=403, detail="Forbidden")
        if self.config.serving_paused and not self.is_local_request(request):
            raise HTTPException(status_code=503, detail="Service paused")
        return ip

    # ── 防暴力破解 ─────────────────────────────────────────────────

    def _check_rate_limit(self, client_key: str) -> None:
        now = time.time()
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT failures, locked_until FROM login_attempts WHERE client_key = ?",
                (client_key,),
            ).fetchone()
            if row and row["locked_until"] > now:
                remain = int(row["locked_until"] - now)
                mins = max(1, (remain + 59) // 60)
                raise HTTPException(
                    status_code=429,
                    detail=f"錯誤次數過多，已暫時鎖定（剩餘約 {mins} 分鐘）",
                )

    def _record_failure(self, client_key: str) -> None:
        now = time.time()
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT failures, locked_until FROM login_attempts WHERE client_key = ?",
                (client_key,),
            ).fetchone()
            failures = (row["failures"] if row else 0) + 1
            locked_until = now + LOCKOUT_SECONDS if failures >= MAX_FAILED_ATTEMPTS else 0.0
            conn.execute(
                """
                INSERT INTO login_attempts (client_key, failures, locked_until, last_attempt_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(client_key) DO UPDATE SET
                    failures = excluded.failures,
                    locked_until = excluded.locked_until,
                    last_attempt_at = excluded.last_attempt_at
                """,
                (client_key, failures, locked_until, now),
            )

    def _clear_failures(self, client_key: str) -> None:
        with self.db.session() as conn:
            conn.execute("DELETE FROM login_attempts WHERE client_key = ?", (client_key,))

    # ── 主密碼與初始化 ─────────────────────────────────────────────

    def is_initialized(self) -> bool:
        with self.db.read() as conn:
            row = conn.execute("SELECT 1 FROM auth_state WHERE id = 1").fetchone()
            return row is not None

    def setup_master_password(self, password: str) -> None:
        if self.is_initialized():
            raise HTTPException(status_code=400, detail="已完成初始化")
        if len(password) < 8:
            raise HTTPException(status_code=400, detail="主密碼至少需要 8 個字元")
        pw_hash = self.ph.hash(password)
        now = time.time()
        with self.db.session() as conn:
            conn.execute(
                "INSERT INTO auth_state (id, password_hash, updated_at) VALUES (1, ?, ?)",
                (pw_hash, now),
            )

    def verify_master_password(self, password: str, client_key: str) -> bool:
        self._check_rate_limit(client_key)
        with self.db.read() as conn:
            row = conn.execute("SELECT password_hash FROM auth_state WHERE id = 1").fetchone()
        if not row:
            raise HTTPException(status_code=400, detail="尚未設定主密碼")
        try:
            self.ph.verify(row["password_hash"], password)
            if self.ph.check_needs_rehash(row["password_hash"]):
                new_hash = self.ph.hash(password)
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE auth_state SET password_hash = ?, updated_at = ? WHERE id = 1",
                        (new_hash, time.time()),
                    )
            self._clear_failures(client_key)
            return True
        except VerifyMismatchError:
            self._record_failure(client_key)
            return False

    def change_master_password(self, current_password: str, new_password: str, client_key: str) -> None:
        if len(new_password) < 8:
            raise HTTPException(status_code=400, detail="新密碼至少需要 8 個字元")
        if not self.verify_master_password(current_password, client_key):
            raise HTTPException(status_code=401, detail="目前密碼不正確")
        new_hash = self.ph.hash(new_password)
        with self.db.session() as conn:
            conn.execute(
                "UPDATE auth_state SET password_hash = ?, updated_at = ? WHERE id = 1",
                (new_hash, time.time()),
            )

    # ── 裝置配對與信任 Cookie ──────────────────────────────────────

    def get_paired_device(self, request: Request, touch: bool = True) -> dict[str, Any] | None:
        token = request.cookies.get(DEVICE_COOKIE) or request.headers.get("x-para-device", "").strip()
        if not token:
            return None
        token_hash = _sha256_hex(token)
        now = time.time()

        with self._cache_lock:
            cached = self._device_cache.get(token_hash)
            if cached is not None:
                if cached["id"] in self._revoked_device_ids:
                    self._device_cache.pop(token_hash, None)
                    return None
                need_persist = touch and (now - cached["_persisted_at"]) >= _DEVICE_PERSIST_INTERVAL_SEC
                if touch:
                    cached["last_seen_at"] = now
                    if need_persist:
                        cached["_persisted_at"] = now
                result = {k: v for k, v in cached.items() if not k.startswith("_")}
            else:
                result = None
                need_persist = False

        if result is not None:
            if need_persist:
                with self.db.session() as conn:
                    conn.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (now, result["id"]))
            return result

        with self.db.read() as conn:
            row = conn.execute(
                "SELECT id, name, ip, created_at, last_seen_at FROM devices WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        if not row:
            return None

        entry = dict(row)
        last_db_seen = float(entry["last_seen_at"] or 0.0)
        need_persist = touch and (now - last_db_seen) >= _DEVICE_PERSIST_INTERVAL_SEC
        if need_persist:
            entry["last_seen_at"] = now
            with self.db.session() as conn:
                conn.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (now, entry["id"]))

        with self._cache_lock:
            self._device_cache[token_hash] = {
                **entry,
                "_persisted_at": now if need_persist else last_db_seen,
            }
        return entry

    def is_device_trusted(self, request: Request) -> bool:
        if self.is_local_request(request):
            return True
        return self.get_paired_device(request, touch=True) is not None

    def start_pairing(self) -> dict[str, Any]:
        url = str(self.config.get("tailscale_origin", "") or "").strip()
        if not url:
            raise HTTPException(
                status_code=400,
                detail="請先在「設定」填入 Tailscale HTTPS 網址（tailscale_origin）後再產生配對碼",
            )
        code = f"{secrets.randbelow(1_000_000):06d}"
        now = time.time()
        self._pairing = {
            "code_hash": _sha256_hex(code),
            "created_at": now,
            "expires_at": now + PAIRING_TTL_SECONDS,
        }
        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        qr_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return {
            "code": code,
            "expires_in": PAIRING_TTL_SECONDS,
            "url": url,
            "qr_data_url": f"data:image/png;base64,{qr_b64}",
        }

    def complete_pairing(
        self,
        request: Request,
        response: Response,
        code: str,
        password: str,
        device_name: str,
        native_client: bool = False,
    ) -> dict[str, Any]:
        ip = self.extract_client_ip(request)
        client_key = f"pair:{ip}"
        self._check_rate_limit(client_key)
        now = time.time()
        if not self._pairing or self._pairing["expires_at"] < now:
            self._record_failure(client_key)
            raise HTTPException(status_code=400, detail="配對碼已過期，請在電腦端重新產生")
        if not secrets.compare_digest(_sha256_hex(code.strip()), self._pairing["code_hash"]):
            self._record_failure(client_key)
            raise HTTPException(status_code=401, detail="配對碼不正確")
        if not self.verify_master_password(password, client_key):
            raise HTTPException(status_code=401, detail="主密碼不正確")

        self._pairing = None
        self._clear_failures(client_key)

        device_id = f"dev_{secrets.token_hex(8)}"
        raw_token = secrets.token_urlsafe(40)
        token_hash = _sha256_hex(raw_token)
        clean_name = (device_name or "Android 裝置").strip()[:48] or "Android 裝置"

        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO devices (id, token_hash, name, ip, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (device_id, token_hash, clean_name, ip, now, now),
            )

        with self._cache_lock:
            self._revoked_device_ids.discard(device_id)
            self._device_cache[token_hash] = {
                "id": device_id,
                "name": clean_name,
                "ip": ip,
                "created_at": now,
                "last_seen_at": now,
                "_persisted_at": now,
            }

        secure_flag = self.is_https_request(request)
        response.set_cookie(
            key=DEVICE_COOKIE,
            value=raw_token,
            max_age=DEVICE_COOKIE_MAX_AGE,
            httponly=True,
            secure=secure_flag,
            samesite="lax",
            path="/",
        )
        raw_session = self.create_session(request, response, device_id=device_id)
        result: dict[str, Any] = {"ok": True, "device_id": device_id, "device_name": clean_name}
        if native_client:
            result["device_token"] = raw_token
            result["session_token"] = raw_session
            result["biometric_token"] = self.issue_native_biometric(device_id)
        return result

    def list_devices(self, request: Request) -> list[dict[str, Any]]:
        current = self.get_paired_device(request, touch=False)
        current_id = current["id"] if current else None
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id, name, ip, created_at, last_seen_at FROM devices ORDER BY last_seen_at DESC"
            ).fetchall()
        with self._cache_lock:
            live_seen = {v["id"]: v["last_seen_at"] for v in self._device_cache.values()}
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "ip": r["ip"],
                "created_at": r["created_at"],
                "last_seen_at": max(float(r["last_seen_at"]), float(live_seen.get(r["id"], 0.0))),
                "is_current": r["id"] == current_id,
            }
            for r in rows
        ]

    def revoke_device(self, device_id: str) -> bool:
        with self.db.session() as conn:
            conn.execute("DELETE FROM sessions WHERE device_id = ?", (device_id,))
            conn.execute("DELETE FROM native_biometrics WHERE device_id = ?", (device_id,))
            cur = conn.execute("DELETE FROM devices WHERE id = ?", (device_id,))
            deleted = cur.rowcount > 0

        with self._cache_lock:
            self._revoked_device_ids.add(device_id)
            for th in [k for k, v in self._device_cache.items() if v.get("id") == device_id]:
                self._device_cache.pop(th, None)
            for th in [k for k, v in self._session_cache.items() if v.get("device_id") == device_id]:
                self._session_cache.pop(th, None)
        return deleted

    def issue_native_biometric(self, device_id: str) -> str:
        bio_id = f"nb_{secrets.token_hex(8)}"
        raw_token = secrets.token_urlsafe(40)
        token_hash = _sha256_hex(raw_token)
        now = time.time()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO native_biometrics (id, device_id, token_hash, created_at, last_used_at)
                VALUES (?, ?, ?, ?, NULL)
                ON CONFLICT(device_id) DO UPDATE SET
                    id = excluded.id,
                    token_hash = excluded.token_hash,
                    created_at = excluded.created_at,
                    last_used_at = NULL
                """,
                (bio_id, device_id, token_hash, now),
            )
        return raw_token

    def unlock_with_native_biometric(
        self,
        request: Request,
        response: Response,
        biometric_token: str,
    ) -> dict[str, Any]:
        dev = self.get_paired_device(request, touch=True)
        if not dev:
            raise HTTPException(status_code=403, detail="裝置尚未配對或已被撤銷")
        ip = self.extract_client_ip(request)
        client_key = f"nbio:{ip}"
        self._check_rate_limit(client_key)
        token_hash = _sha256_hex(biometric_token.strip())
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT id, token_hash FROM native_biometrics WHERE device_id = ?",
                (dev["id"],),
            ).fetchone()
        if not row or not secrets.compare_digest(token_hash, row["token_hash"]):
            self._record_failure(client_key)
            raise HTTPException(status_code=401, detail="硬體指紋憑證無效，請改用主密碼登入")
        self._clear_failures(client_key)
        with self.db.session() as conn:
            conn.execute(
                "UPDATE native_biometrics SET last_used_at = ? WHERE id = ?",
                (time.time(), row["id"]),
            )
        raw_session = self.create_session(request, response, device_id=dev["id"])
        return {"ok": True, "session_token": raw_session}

    # ── 滑動短效 Session（記憶體快取 + 90s 寫入節流）────────────────

    def _session_ttl_for_request(self, request: Request) -> int:
        if self.is_local_request(request):
            return LOCAL_SESSION_TTL_SECONDS
        return max(30, int(self.config.get("idle_lock_seconds", 300)))

    def create_session(self, request: Request, response: Response, device_id: str | None = None) -> str:
        raw_token = secrets.token_urlsafe(40)
        token_hash = _sha256_hex(raw_token)
        now = time.time()
        idle_ttl = self._session_ttl_for_request(request)
        expires_at = now + idle_ttl
        ip = self.extract_client_ip(request)
        if device_id is None:
            dev = self.get_paired_device(request, touch=False)
            device_id = dev["id"] if dev else None

        should_cleanup = False
        with self._cache_lock:
            if (now - self._last_session_cleanup_at) >= _SESSION_CLEANUP_INTERVAL_SEC:
                self._last_session_cleanup_at = now
                should_cleanup = True
                for k in [k for k, v in self._session_cache.items() if float(v["expires_at"]) < now]:
                    self._session_cache.pop(k, None)

        with self.db.session() as conn:
            if should_cleanup:
                conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                """
                INSERT INTO sessions (token_hash, device_id, ip, created_at, last_active_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token_hash, device_id, ip, now, now, expires_at),
            )

        with self._cache_lock:
            self._session_cache[token_hash] = {
                "token_hash": token_hash,
                "device_id": device_id,
                "ip": ip,
                "created_at": now,
                "last_active_at": now,
                "expires_at": expires_at,
                "_persisted_at": now,
            }

        secure_flag = self.is_https_request(request)
        response.set_cookie(
            key=SESSION_COOKIE,
            value=raw_token,
            httponly=True,
            secure=secure_flag,
            samesite="lax",
            path="/",
        )
        return raw_token

    def get_active_session(self, request: Request, touch: bool = True) -> dict[str, Any] | None:
        raw_token = request.cookies.get(SESSION_COOKIE)
        if not raw_token:
            return None
        if not self.is_device_trusted(request):
            return None
        token_hash = _sha256_hex(raw_token)
        now = time.time()
        idle_ttl = self._session_ttl_for_request(request)
        persist_interval = min(_SESSION_PERSIST_INTERVAL_SEC, max(15.0, idle_ttl * 0.4))

        with self._cache_lock:
            cached = self._session_cache.get(token_hash)
            if cached is not None:
                dev_id = cached.get("device_id")
                if dev_id and dev_id in self._revoked_device_ids:
                    self._session_cache.pop(token_hash, None)
                    return None
                if float(cached["expires_at"]) < now:
                    self._session_cache.pop(token_hash, None)
                    expired_hit = True
                else:
                    expired_hit = False
                    need_persist = False
                    if touch:
                        cached["last_active_at"] = now
                        cached["expires_at"] = now + idle_ttl
                        if (now - float(cached["_persisted_at"])) >= persist_interval:
                            cached["_persisted_at"] = now
                            need_persist = True
                    snap = {k: v for k, v in cached.items() if not k.startswith("_")}
                    if not need_persist:
                        return snap
                    new_exp = snap["expires_at"]
            else:
                expired_hit = False
                snap = None
                new_exp = 0.0

        if expired_hit:
            with self.db.session() as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            return None

        if snap is not None:
            with self.db.session() as conn:
                conn.execute(
                    "UPDATE sessions SET last_active_at = ?, expires_at = ? WHERE token_hash = ?",
                    (now, new_exp, token_hash),
                )
            return snap

        # Cache miss：從 SQLite 唯讀載入一次並進快取
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT token_hash, device_id, ip, created_at, last_active_at, expires_at FROM sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if not row:
                return None
            if float(row["expires_at"]) < now:
                row_expired = True
                dev_ok = True
            else:
                row_expired = False
                dev_ok = True
                if row["device_id"]:
                    dev = conn.execute("SELECT 1 FROM devices WHERE id = ?", (row["device_id"],)).fetchone()
                    dev_ok = dev is not None

        if row_expired or not dev_ok:
            with self.db.session() as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            return None

        entry = dict(row)
        last_db_active = float(entry["last_active_at"] or 0.0)
        need_persist = touch and (now - last_db_active) >= persist_interval
        if touch:
            entry["last_active_at"] = now
            entry["expires_at"] = now + idle_ttl
            if need_persist:
                with self.db.session() as conn:
                    conn.execute(
                        "UPDATE sessions SET last_active_at = ?, expires_at = ? WHERE token_hash = ?",
                        (now, entry["expires_at"], token_hash),
                    )

        with self._cache_lock:
            self._session_cache[token_hash] = {
                **entry,
                "_persisted_at": now if need_persist else last_db_active,
            }
        return entry

    def destroy_session(self, request: Request, response: Response) -> None:
        raw_token = request.cookies.get(SESSION_COOKIE)
        if raw_token:
            token_hash = _sha256_hex(raw_token)
            with self._cache_lock:
                self._session_cache.pop(token_hash, None)
            with self.db.session() as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        response.delete_cookie(key=SESSION_COOKIE, path="/")

    def require_authenticated(self, request: Request) -> dict[str, Any]:
        self.enforce_network_boundary(request)
        sess = self.get_active_session(request, touch=True)
        if not sess:
            raise HTTPException(status_code=401, detail="Locked")
        return sess

    # ── WebAuthn / Passkey ─────────────────────────────────────────

    def _cleanup_challenges_locked(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        expired = [k for k, v in self._challenges.items() if v["expires_at"] < ts]
        for k in expired:
            self._challenges.pop(k, None)
        if len(self._challenges) > _MAX_CHALLENGES:
            # 逾時以外若仍超過上限，優先淘汰最快過期的挑戰以防記憶體膨脹
            overflow = len(self._challenges) - _MAX_CHALLENGES
            oldest = sorted(self._challenges.items(), key=lambda kv: float(kv[1]["expires_at"]))
            for k, _ in oldest[:overflow]:
                self._challenges.pop(k, None)

    def _cleanup_challenges(self) -> None:
        with self._challenges_lock:
            self._cleanup_challenges_locked()

    def has_passkeys_for_rp(self, rp_id: str) -> bool:
        with self.db.read() as conn:
            row = conn.execute("SELECT 1 FROM passkeys WHERE rp_id = ? LIMIT 1", (rp_id,)).fetchone()
            return row is not None

    def list_passkeys(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id, name, rp_id, created_at, last_used_at FROM passkeys ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_passkey(self, passkey_id: str) -> bool:
        with self.db.session() as conn:
            cur = conn.execute("DELETE FROM passkeys WHERE id = ?", (passkey_id,))
            return cur.rowcount > 0

    def begin_passkey_registration(self, request: Request) -> dict[str, Any]:
        if not self.can_use_passkey(request):
            raise HTTPException(status_code=400, detail="目前網址不支援生物辨識，請改用 Tailscale HTTPS 或 localhost")
        origin, rp_id = self.get_origin_and_rp(request)
        self._cleanup_challenges()
        with self.db.read() as conn:
            existing = conn.execute("SELECT credential_id FROM passkeys WHERE rp_id = ?", (rp_id,)).fetchall()
        exclude = [
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"]))
            for r in existing
        ]
        options = generate_registration_options(
            rp_id=rp_id,
            rp_name=self.config.get("app_name", "Para"),
            user_id=b"para-owner",
            user_name="owner",
            user_display_name="Owner",
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=exclude,
        )
        challenge_key = secrets.token_urlsafe(24)
        with self._challenges_lock:
            self._cleanup_challenges_locked()
            self._challenges[challenge_key] = {
                "kind": "register",
                "challenge": options.challenge,
                "origin": origin,
                "rp_id": rp_id,
                "expires_at": time.time() + CHALLENGE_TTL_SECONDS,
            }
            if len(self._challenges) > _MAX_CHALLENGES:
                self._cleanup_challenges_locked()
        return {
            "challenge_key": challenge_key,
            "options": json.loads(options_to_json(options)),
        }

    def finish_passkey_registration(
        self,
        challenge_key: str,
        credential: dict[str, Any],
        name: str,
    ) -> dict[str, Any]:
        with self._challenges_lock:
            self._cleanup_challenges_locked()
            entry = self._challenges.pop(challenge_key, None)
        if not entry or entry["kind"] != "register":
            raise HTTPException(status_code=400, detail="註冊驗證已過期，請再試一次")
        try:
            verified = verify_registration_response(
                credential=credential,
                expected_challenge=entry["challenge"],
                expected_origin=entry["origin"],
                expected_rp_id=entry["rp_id"],
                require_user_verification=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"生物辨識註冊失敗：{exc}") from exc

        pk_id = f"pk_{secrets.token_hex(8)}"
        cred_b64 = bytes_to_base64url(verified.credential_id)
        clean_name = (name or "生物辨識金鑰").strip()[:48] or "生物辨識金鑰"
        now = time.time()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO passkeys (id, credential_id, public_key, sign_count, name, rp_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pk_id,
                    cred_b64,
                    verified.credential_public_key,
                    verified.sign_count,
                    clean_name,
                    entry["rp_id"],
                    now,
                ),
            )
        return {"ok": True, "id": pk_id, "name": clean_name}

    def begin_passkey_login(self, request: Request) -> dict[str, Any]:
        if not self.can_use_passkey(request):
            raise HTTPException(status_code=400, detail="目前網址不支援生物辨識")
        origin, rp_id = self.get_origin_and_rp(request)
        self._cleanup_challenges()
        with self.db.read() as conn:
            rows = conn.execute("SELECT credential_id FROM passkeys WHERE rp_id = ?", (rp_id,)).fetchall()
        if not rows:
            raise HTTPException(status_code=400, detail="尚未註冊生物辨識金鑰")
        allow = [
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"]))
            for r in rows
        ]
        options = generate_authentication_options(
            rp_id=rp_id,
            allow_credentials=allow,
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        challenge_key = secrets.token_urlsafe(24)
        with self._challenges_lock:
            self._cleanup_challenges_locked()
            self._challenges[challenge_key] = {
                "kind": "login",
                "challenge": options.challenge,
                "origin": origin,
                "rp_id": rp_id,
                "expires_at": time.time() + CHALLENGE_TTL_SECONDS,
            }
            if len(self._challenges) > _MAX_CHALLENGES:
                self._cleanup_challenges_locked()
        return {
            "challenge_key": challenge_key,
            "options": json.loads(options_to_json(options)),
        }

    def finish_passkey_login(
        self,
        request: Request,
        response: Response,
        challenge_key: str,
        credential: dict[str, Any],
    ) -> dict[str, Any]:
        ip = self.extract_client_ip(request)
        client_key = f"passkey:{ip}"
        self._check_rate_limit(client_key)
        with self._challenges_lock:
            self._cleanup_challenges_locked()
            entry = self._challenges.pop(challenge_key, None)
        if not entry or entry["kind"] != "login":
            raise HTTPException(status_code=400, detail="解鎖驗證已過期，請再試一次")

        raw_id = credential.get("id") or credential.get("rawId") or ""
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT id, credential_id, public_key, sign_count FROM passkeys WHERE credential_id = ? AND rp_id = ?",
                (raw_id, entry["rp_id"]),
            ).fetchone()
        if not row:
            self._record_failure(client_key)
            raise HTTPException(status_code=401, detail="找不到對應的生物辨識金鑰")

        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=entry["challenge"],
                expected_rp_id=entry["rp_id"],
                expected_origin=entry["origin"],
                credential_public_key=row["public_key"],
                credential_current_sign_count=row["sign_count"],
                require_user_verification=True,
            )
        except Exception as exc:
            self._record_failure(client_key)
            raise HTTPException(status_code=401, detail=f"生物辨識驗證失敗：{exc}") from exc

        self._clear_failures(client_key)
        with self.db.session() as conn:
            conn.execute(
                "UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?",
                (verified.new_sign_count, time.time(), row["id"]),
            )
        self.create_session(request, response)
        return {"ok": True}


def apply_no_store_headers(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
