from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.deps import get_config, get_security, require_auth
from app.schemas.models import (
    ChangePasswordBody,
    NativeUnlockBody,
    PairCompleteBody,
    PasskeyLoginVerifyBody,
    PasskeyRegisterVerifyBody,
    PasswordBody,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.get("/status")
def auth_status(request: Request):
    security = get_security(request)
    cfg = get_config(request)
    _, rp_id = security.get_origin_and_rp(request)
    is_local = security.is_local_request(request)
    paired = security.is_device_trusted(request)
    sess = security.get_active_session(request, touch=False)
    return {
        "initialized": security.is_initialized(),
        "is_local": is_local,
        "manual_lock_only": is_local,
        "device_paired": paired,
        "authenticated": sess is not None,
        "has_passkey": security.has_passkeys_for_rp(rp_id),
        "can_use_passkey": security.can_use_passkey(request),
        "idle_lock_seconds": int(cfg.get("idle_lock_seconds", 300)),
        "serving_paused": cfg.serving_paused,
        "tailscale_origin": cfg.get("tailscale_origin", ""),
        "app_name": cfg.get("app_name", "Para"),
        "thumb_preview_mode": str(cfg.get("thumb_preview_mode", "blur")),
        "thumb_blur_level": str(cfg.get("thumb_blur_level", "medium")),
    }


@router.post("/setup")
def auth_setup(body: PasswordBody, request: Request, response: Response):
    security = get_security(request)
    if not security.is_local_request(request):
        raise HTTPException(status_code=403, detail="初始設定僅限本機電腦操作")
    security.setup_master_password(body.password)
    security.create_session(request, response)
    return {"ok": True}


@router.post("/login")
def auth_login(body: PasswordBody, request: Request, response: Response):
    security = get_security(request)
    if not security.is_initialized():
        raise HTTPException(status_code=400, detail="請先在電腦本機完成主密碼初始化")
    if not security.is_device_trusted(request):
        raise HTTPException(status_code=403, detail="裝置尚未配對")
    ip = security.extract_client_ip(request)
    if not security.verify_master_password(body.password, f"login:{ip}"):
        raise HTTPException(status_code=401, detail="主密碼不正確")
    raw_session = security.create_session(request, response)
    return {"ok": True, "session_token": raw_session}


@router.post("/lock")
def auth_lock(request: Request, response: Response):
    get_security(request).destroy_session(request, response)
    return {"ok": True}


@router.post("/change-password", dependencies=[Depends(require_auth)])
def auth_change_password(body: ChangePasswordBody, request: Request):
    security = get_security(request)
    ip = security.extract_client_ip(request)
    security.change_master_password(body.current_password, body.new_password, f"chg:{ip}")
    return {"ok": True}


@router.post("/pair/start", dependencies=[Depends(require_auth)])
def auth_pair_start(request: Request):
    security = get_security(request)
    if not security.is_local_request(request):
        raise HTTPException(status_code=403, detail="僅限本機電腦產生配對碼")
    return security.start_pairing()


@router.post("/pair/complete")
def auth_pair_complete(body: PairCompleteBody, request: Request, response: Response):
    security = get_security(request)
    if not security.is_initialized():
        raise HTTPException(status_code=400, detail="請先在電腦本機完成初始化")
    return security.complete_pairing(
        request,
        response,
        body.code,
        body.password,
        body.device_name,
        body.native_client,
    )


@router.post("/native/enroll", dependencies=[Depends(require_auth)])
def auth_native_enroll(request: Request):
    security = get_security(request)
    dev = security.get_paired_device(request)
    if not dev:
        raise HTTPException(status_code=403, detail="僅限已配對之原生行動裝置使用")
    return {"ok": True, "biometric_token": security.issue_native_biometric(dev["id"])}


@router.post("/native/unlock")
def auth_native_unlock(body: NativeUnlockBody, request: Request, response: Response):
    return get_security(request).unlock_with_native_biometric(request, response, body.biometric_token)


@router.get("/devices", dependencies=[Depends(require_auth)])
def auth_list_devices(request: Request):
    return {"devices": get_security(request).list_devices(request)}


@router.delete("/devices/{device_id}", dependencies=[Depends(require_auth)])
def auth_revoke_device(device_id: str, request: Request):
    if not get_security(request).revoke_device(device_id):
        raise HTTPException(status_code=404, detail="找不到此裝置")
    return {"ok": True}


@router.post("/passkey/register/options", dependencies=[Depends(require_auth)])
def passkey_reg_options(request: Request):
    return get_security(request).begin_passkey_registration(request)


@router.post("/passkey/register/verify", dependencies=[Depends(require_auth)])
def passkey_reg_verify(body: PasskeyRegisterVerifyBody, request: Request):
    return get_security(request).finish_passkey_registration(body.challenge_key, body.credential, body.name)


@router.post("/passkey/login/options")
def passkey_login_options(request: Request):
    security = get_security(request)
    if not security.is_device_trusted(request):
        raise HTTPException(status_code=403, detail="裝置尚未配對")
    return security.begin_passkey_login(request)


@router.post("/passkey/login/verify")
def passkey_login_verify(body: PasskeyLoginVerifyBody, request: Request, response: Response):
    security = get_security(request)
    if not security.is_device_trusted(request):
        raise HTTPException(status_code=403, detail="裝置尚未配對")
    return security.finish_passkey_login(request, response, body.challenge_key, body.credential)


@router.get("/passkeys", dependencies=[Depends(require_auth)])
def list_passkeys(request: Request):
    return {"passkeys": get_security(request).list_passkeys()}


@router.delete("/passkeys/{passkey_id}", dependencies=[Depends(require_auth)])
def delete_passkey(passkey_id: str, request: Request):
    if not get_security(request).delete_passkey(passkey_id):
        raise HTTPException(status_code=404, detail="找不到此生物辨識金鑰")
    return {"ok": True}
