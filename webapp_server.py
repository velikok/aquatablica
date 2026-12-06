import asyncio
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from urllib.parse import parse_qsl
from aiohttp import web

from data_manager import staff_mgr, load_config

logger = logging.getLogger("AQUA_WEBAPP")
WEBAPP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")


def verify_telegram_init_data(init_data: str, bot_token: str, max_age_sec: int = 86400) -> dict | None:
    """
    Криптографическая проверка Telegram WebApp initData (HMAC-SHA256 по стандарту Telegram).
    Возвращает словарь пользователя {"id": ..., "username": ..., "first_name": ...} или None.
    """
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None

        auth_date = int(pairs.get("auth_date", "0"))
        if auth_date <= 0 or (time.time() - auth_date) > max_age_sec:
            return None

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(expected_hash, received_hash):
            return None

        user_raw = pairs.get("user")
        if not user_raw:
            return None
        return json.loads(user_raw)
    except Exception:
        return None


def _is_senior(user_id: int, adm: dict | None, cfg: dict) -> bool:
    perm_ids = set(cfg.get("permanent_access_ids", [1399524277]))
    admin_ids = set(cfg.get("admin_ids", [1399524277, 5594041416])) | perm_ids
    if user_id in admin_ids:
        return True
    if not adm:
        return False
    if adm.get("is_permanent_fallback"):
        return True
    role = str(adm.get("role", "")).lower()
    if any(w in role for w in ("главный", "заместитель главного", "куратор")):
        return True
    try:
        return float(adm.get("lvl", "0")) >= 4
    except Exception:
        return False


def _authenticate_request(request: web.Request):
    """
    Аутентифицирует запрос Mini App через X-Telegram-Init-Data.
    Для локального предпросмотра на 127.0.0.1 поддерживает ?preview=owner (только localhost).
    """
    cfg = load_config()
    bot_token = cfg.get("bot_token", "")
    init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
    if not init_data:
        auth_hdr = request.headers.get("Authorization", "").strip()
        if auth_hdr.lower().startswith("tma "):
            init_data = auth_hdr[4:].strip()
    if not init_data:
        init_data = request.query.get("initData", "").strip()

    if init_data:
        tg_user = verify_telegram_init_data(init_data, bot_token)
        if not tg_user:
            return None, None, False, "Недействительная подпись Telegram WebApp"
        uid = int(tg_user["id"])
        uname = tg_user.get("username")
        fname = tg_user.get("first_name")
        adm = staff_mgr.resolve_user_profile(uid, uname, fname)
        if not adm:
            return tg_user, None, False, "Доступ запрещён. Ваш Telegram ID не найден в таблице администрации."
        return tg_user, adm, _is_senior(uid, adm, cfg), None

    # Безопасный локальный предпросмотр (исключительно с 127.0.0.1 / ::1)
    peer = request.remote or ""
    if peer in ("127.0.0.1", "::1") and request.query.get("preview") == "owner":
        uid = 1399524277
        tg_user = {"id": uid, "username": "velikok", "first_name": "Кирилл"}
        adm = staff_mgr.resolve_user_profile(uid, "velikok", "Кирилл")
        return tg_user, adm, True, None

    return None, None, False, "Откройте приложение через кнопку в Telegram-боте."


async def handle_index(request: web.Request) -> web.StreamResponse:
    index_path = os.path.join(WEBAPP_DIR, "index.html")
    if not os.path.isfile(index_path):
        return web.Response(text="Mini App index.html not found", status=404)
    resp = web.FileResponse(index_path)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


async def handle_api_me(request: web.Request) -> web.Response:
    tg_user, adm, senior, err = _authenticate_request(request)
    if err:
        return web.json_response({"ok": False, "error": err}, status=403)
    return web.json_response({
        "ok": True,
        "profile": adm,
        "is_senior": senior,
        "last_update_str": staff_mgr.last_update_str,
        "total_admins": len(staff_mgr.admins_by_nick),
    })


async def handle_api_staff(request: web.Request) -> web.Response:
    tg_user, adm, senior, err = _authenticate_request(request)
    if err:
        return web.json_response({"ok": False, "error": err}, status=403)
    if not senior:
        return web.json_response({"ok": False, "error": "Раздел доступен только руководству."}, status=403)

    admins = staff_mgr.get_all_admins_sorted()
    summary = staff_mgr.get_summary_stats()
    return web.json_response({
        "ok": True,
        "admins": admins,
        "summary": summary,
        "last_update_str": staff_mgr.last_update_str,
    })


async def handle_api_refresh(request: web.Request) -> web.Response:
    tg_user, adm, senior, err = _authenticate_request(request)
    if err:
        return web.json_response({"ok": False, "error": err}, status=403)

    # Троттлинг 20 секунд для обычных админов, без ограничений для руководства
    if not senior and (time.time() - staff_mgr.last_update_ts) < 20:
        return web.json_response({
            "ok": True,
            "throttled": True,
            "message": "Данные уже актуальны",
            "last_update_str": staff_mgr.last_update_str,
        })

    ok, msg = await asyncio.to_thread(staff_mgr.fetch_and_parse)
    if not ok:
        return web.json_response({"ok": False, "error": msg}, status=502)

    uid = int(tg_user["id"])
    fresh_adm = staff_mgr.resolve_user_profile(uid, tg_user.get("username"), tg_user.get("first_name"))
    return web.json_response({
        "ok": True,
        "message": msg,
        "profile": fresh_adm,
        "last_update_str": staff_mgr.last_update_str,
        "total_admins": len(staff_mgr.admins_by_nick),
    })


def create_webapp() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/me", handle_api_me)
    app.router.add_get("/api/staff", handle_api_staff)
    app.router.add_post("/api/refresh", handle_api_refresh)
    app.router.add_get("/api/refresh", handle_api_refresh)
    if os.path.isdir(WEBAPP_DIR):
        app.router.add_static("/assets", WEBAPP_DIR)
    return app


def start_webapp_server_in_thread(host: str = "0.0.0.0", port: int = 8080) -> threading.Thread:
    """Запускает aiohttp-сервер Mini App в отдельном daemon-потоке."""
    def _runner():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        app = create_webapp()
        runner = web.AppRunner(app)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, host, port)
        loop.run_until_complete(site.start())
        logger.info(f"Telegram Mini App сервер запущен на http://{host}:{port}")
        loop.run_forever()

    th = threading.Thread(target=_runner, name="WebAppServer", daemon=True)
    th.start()
    return th


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    staff_mgr.fetch_and_parse()
    cfg = load_config()
    port = int(cfg.get("webapp_port", 8080))
    web.run_app(create_webapp(), host="0.0.0.0", port=port)
