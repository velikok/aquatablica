import os
import sys
import time
import json
import base64
import io
import zipfile
import sqlite3
import html
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ET
import requests

MSK_TZ = timezone(timedelta(hours=3))

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")
DB_PATH = os.path.join(os.path.dirname(__file__), "staff.db")

# Постоянный доступ руководства (сохраняется даже если строка отсутствует или изменена в таблице)
PERMANENT_MANAGEMENT_PROFILES = {
    1399524277: ("Toshiro_Forester", "Основной Заместитель ГА"),
    5111765486: ("Andrey_Kawai", "Главный Администратор"),
    1968951400: ("Kamil_Lewandowski", "Заместитель ГА"),
    5594041416: ("Den_Celov", "Куратор Администрации"),
    1848954090: ("Martin_Gruenberg", "Куратор Организаций"),
    1509034060: ("Roma_Frimov", "Куратор Агентов Поддержки"),
    6359824268: ("Step_Makfa", "Заместитель Кур. Агентов Поддержки"),
    5640748279: ("Sofiya_Moreno", "Заместитель Кур. Администрации"),
    1643221417: ("Aleksei_Islamov", "Заместитель Кур. организаций"),
}

def load_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            pass
            
    env_token = os.environ.get("BOT_TOKEN")
    if env_token:
        cfg["bot_token"] = env_token.strip()
    env_proxy = os.environ.get("GOOGLE_PROXY_URL")
    if env_proxy:
        cfg["google_proxy_url"] = env_proxy.strip()
    env_webapp = os.environ.get("WEBAPP_URL")
    if env_webapp:
        cfg["webapp_url"] = env_webapp.strip()
    env_port = os.environ.get("PORT") or os.environ.get("WEBAPP_PORT")
    if env_port and str(env_port).isdigit():
        cfg["webapp_port"] = int(env_port)

    # Перманентный доступ для владельца и руководства (сохраняется даже без строки в таблице)
    perm_ids = set(cfg.get("permanent_access_ids", []))
    perm_ids.update(PERMANENT_MANAGEMENT_PROFILES.keys())
    env_perm = os.environ.get("PERMANENT_ACCESS_IDS", "")
    for part in env_perm.split(","):
        if part.strip().isdigit():
            perm_ids.add(int(part.strip()))
    cfg["permanent_access_ids"] = sorted(perm_ids)

    return cfg

# --- SQLite Database for persistent Telegram ID <-> Nickname bindings ---
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_links (
            telegram_id INTEGER PRIMARY KEY,
            nickname TEXT NOT NULL,
            username TEXT,
            linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()

init_db()

def db_get_linked_nick(telegram_id):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("SELECT nickname FROM user_links WHERE telegram_id = ?", (telegram_id,))
        row = cur.fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:
        return None

def db_set_link(telegram_id, nickname, username=None):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO user_links (telegram_id, nickname, username, linked_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(telegram_id) DO UPDATE SET
                nickname = excluded.nickname,
                username = excluded.username,
                linked_at = CURRENT_TIMESTAMP
        """, (telegram_id, nickname, username))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"[DB Error] {e}")
        return False

# --- XLSX Parsing Helpers ---
def excel_date_to_str(serial):
    if not serial or serial == '-':
        return '-'
    try:
        f = float(serial)
        base = datetime(1899, 12, 30)
        dt = base + timedelta(days=f)
        return dt.strftime("%d.%m.%Y")
    except Exception:
        return str(serial)

def parse_date_to_datetime(dt_str):
    if not dt_str or dt_str == '-':
        return None
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(dt_str.strip(), fmt)
        except Exception:
            pass
    return None

def parse_xlsx_sheets(z):
    ns = {
        'main': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
        'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    }
    wb_rels = {}
    if 'xl/_rels/workbook.xml.rels' in z.namelist():
        rels_tree = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
        for rel in rels_tree:
            wb_rels[rel.attrib.get('Id')] = 'xl/' + rel.attrib.get('Target').lstrip('/')
            
    wb_tree = ET.fromstring(z.read('xl/workbook.xml'))
    sheets = {}
    for s in wb_tree.findall('.//main:sheet', ns):
        s_name = s.attrib.get('name')
        r_id = s.attrib.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
        sheet_path = wb_rels.get(r_id)
        sheets[s_name] = sheet_path
        
    shared_strings = []
    if 'xl/sharedStrings.xml' in z.namelist():
        ss_tree = ET.fromstring(z.read('xl/sharedStrings.xml'))
        for si in ss_tree.findall('.//main:si', ns):
            texts = [t.text for t in si.findall('.//main:t', ns) if t.text]
            shared_strings.append(''.join(texts))
            
    return sheets, shared_strings

def read_sheet_cells(z, sheet_rel, shared_strings):
    ns = {'main': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    sheet_tree = ET.fromstring(z.read(sheet_rel))
    rows = {}
    for row in sheet_tree.findall('.//main:row', ns):
        r_idx = int(row.attrib.get('r'))
        rows[r_idx] = {}
        for c in row.findall('main:c', ns):
            r_coord = c.attrib.get('r')
            col_letters = ''.join([ch for ch in r_coord if ch.isalpha()])
            col_num = 0
            for ch in col_letters:
                col_num = col_num * 26 + (ord(ch.upper()) - ord('A') + 1)
                
            t_type = c.attrib.get('t')
            v_elem = c.find('main:v', ns)
            val = v_elem.text if v_elem is not None else None
            if t_type == 's' and val is not None and int(val) < len(shared_strings):
                val = shared_strings[int(val)]
            elif t_type == 'inlineStr':
                is_elem = c.find('.//main:t', ns)
                val = is_elem.text if is_elem is not None else None
                
            rows[r_idx][col_num] = val
    return rows

def is_management_role(adm) -> bool:
    """Руководство администрации: от Заместителя Куратора включительно и выше."""
    if not adm:
        return False
    if adm.get("is_permanent_fallback"):
        return True
    role = str(adm.get("role", "")).lower()
    mgmt_keywords = (
        "главный",
        "заместитель га",
        "заместитель главного",
        "зга",
        "озга",
        "куратор",
        "зам. кур",
        "зам кур",
        "зам.кур",
        "заместитель кур",
        "спец. адм",
        "специальный адм",
        "руководитель",
    )
    if any(w in role for w in mgmt_keywords):
        return True
    try:
        lvl = float(str(adm.get("lvl", "0")).replace(",", "."))
        if lvl >= 5:
            return True
    except Exception:
        pass
    return False


# --- Data Manager Class ---
class StaffDataManager:
    def __init__(self):
        self.admins_by_nick = {}       # nick_lower -> admin_dict
        self.admins_by_tg_id = {}      # tg_id_str -> admin_dict
        self.admins_by_username = {}   # username_lower -> admin_dict
        self.last_update_ts = 0
        self.last_update_str = "Никогда"

    def fetch_and_parse(self):
        cfg = load_config()
        default_proxy = "https://script.google.com/macros/s/AKfycbwQAb97BfCcTSJHCwWA14-Vx94-6NiohaPUSkI5NCNtzEk4uPrm-r2QX_zV6-FWbDMd9g/exec"
        proxy_url = cfg.get("google_proxy_url") or default_proxy
        sheet_id = cfg.get("admin_spreadsheet_id", "1gce8NCNe6pw7Gti3QAr-C1EeQn4kiVwv6xRaj09mziM")
        
        if not proxy_url:
            print("[StaffData] Ошибка: google_proxy_url не задан в config.json!")
            return False, "Google Proxy URL не задан"

        try:
            sep = "&" if "?" in proxy_url else "?"
            url = f"{proxy_url}{sep}id={sheet_id}"
            resp = requests.get(url, timeout=35, allow_redirects=True)
            if resp.status_code != 200:
                return False, f"Ошибка загрузки таблицы (HTTP {resp.status_code})"
                
            raw = resp.content
            # Check for base64 encoded payload
            text_head = resp.text.strip()
            if text_head.startswith("UEsDB"):
                try:
                    raw = base64.b64decode(text_head)
                except Exception:
                    pass
                    
            if raw[:2] != b'PK':
                return False, "Полученные данные не являются файлом Excel (xlsx)"

            z = zipfile.ZipFile(io.BytesIO(raw))
            sheets, shared_strings = parse_xlsx_sheets(z)
            
            main_sheet_rel = sheets.get("Администрация AQUA")
            if not main_sheet_rel:
                # Fallback to first sheet
                main_sheet_rel = next(iter(sheets.values()))
                
            rows = read_sheet_cells(z, main_sheet_rel, shared_strings)
            
            # Автоматически определяем столбцы Telegram и TG ID по заголовкам (защита от сдвига колонок)
            tg_user_col = 46
            tg_id_col = 47
            for hdr_idx in (1, 2, 3):
                hdr_row = rows.get(hdr_idx, {})
                for col_i, h_val in hdr_row.items():
                    h_low = str(h_val or "").strip().lower()
                    if h_low == "telegram":
                        tg_user_col = col_i
                    elif h_low in ("tg id", "telegram id", "tg_id"):
                        tg_id_col = col_i

            new_by_nick = {}
            new_by_tg_id = {}
            new_by_username = {}
            
            for r_idx, r in rows.items():
                nick = r.get(1)
                if not nick or '_' not in str(nick) or str(nick).strip().startswith('Ник'):
                    continue
                    
                def _cstr(col, default="-"):
                    val = r.get(col)
                    if val is None:
                        return default
                    s = str(val).strip()
                    return s if s else default

                def _normalize_lvl(raw_val):
                    s = str(raw_val).replace('.0', '').strip()
                    if not s or s == '-':
                        return '-'
                    try:
                        num = float(s.replace(',', '.'))
                        # Google Sheets auto-converts "2.5" -> date 02.05.2026 (Excel serial ~46144)
                        if 30000 <= num <= 60000:
                            dt = datetime(1899, 12, 30) + timedelta(days=int(num))
                            if 1 <= dt.day <= 9 and 1 <= dt.month <= 9:
                                return f"{dt.day}.{dt.month}"
                            return "-"
                    except Exception:
                        pass
                    return s

                clean_nick = str(nick).strip()
                lvl = _normalize_lvl(_cstr(2))
                role = _cstr(3)
                inactive = _cstr(5).replace('.0', '').strip()
                no_norm = _cstr(6).replace('.0', '').strip()
                norm_days = _cstr(7).replace('.0', '').strip()
                oral_rep = _cstr(8)
                warn_rep = _cstr(9)
                strict_rep = _cstr(10)
                tokens = _cstr(11).replace('.0', '').strip()
                points = _cstr(12).replace('.0', '').strip()
                immune_warn = _cstr(13)
                immune_rep = _cstr(14)
                last_prom = excel_date_to_str(r.get(15))
                appointed = excel_date_to_str(r.get(16))
                
                # Telegram metadata (динамически найденные столбцы Telegram и TG ID)
                val_tg_user = r.get(tg_user_col)
                tg_username = str(val_tg_user).strip().lstrip('@') if val_tg_user is not None else ""
                val_tg_id = r.get(tg_id_col)
                raw_tg_id = str(val_tg_id).strip() if val_tg_id is not None else ""
                clean_tg_id = ""
                if raw_tg_id and raw_tg_id != '-':
                    try:
                        clean_tg_id = str(int(float(raw_tg_id)))
                    except Exception:
                        digits = ''.join(ch for ch in raw_tg_id.split('.')[0] if ch.isdigit())
                        clean_tg_id = digits
                
                # Calculate days on post
                days_on_post = None
                dt_app = parse_date_to_datetime(appointed)
                if dt_app:
                    days_on_post = (datetime.now() - dt_app).days
                    
                info = {
                    "nick": clean_nick,
                    "lvl": lvl if lvl else "-",
                    "role": role if role else "-",
                    "inactive": inactive if inactive else "-",
                    "no_norm": no_norm if no_norm else "-",
                    "norm_days": norm_days if norm_days else "-",
                    "oral_rep": oral_rep if oral_rep else "0 из 2",
                    "warn_rep": warn_rep if warn_rep else "0 из 2",
                    "strict_rep": strict_rep if strict_rep else "0 из 3",
                    "tokens": tokens if tokens else "-",
                    "points": points if points else "-",
                    "immune_warn": immune_warn if immune_warn else "-",
                    "immune_rep": immune_rep if immune_rep else "-",
                    "last_prom": last_prom,
                    "appointed": appointed,
                    "days_on_post": days_on_post,
                    "tg_username": tg_username,
                    "tg_id": clean_tg_id
                }
                
                new_by_nick[clean_nick.lower()] = info
                if tg_username and tg_username != '-':
                    new_by_username[tg_username.lower()] = info
                if clean_tg_id and clean_tg_id.isdigit():
                    new_by_tg_id[clean_tg_id] = info
                    
            self.admins_by_nick = new_by_nick
            self.admins_by_tg_id = new_by_tg_id
            self.admins_by_username = new_by_username
            self.last_update_ts = time.time()
            self.last_update_str = datetime.now(MSK_TZ).strftime("%d.%m.%Y %H:%M:%S (МСК)")
            
            print(f"[StaffData] Успешно загружено администраторов: {len(new_by_nick)}")
            return True, f"Загружено {len(new_by_nick)} администраторов"
            
        except Exception as e:
            print(f"[StaffData Error] {e}")
            return False, str(e)

    def find_admin_for_telegram_user(self, telegram_id, telegram_username=None):
        """Проверка доступа по точному совпадению TG ID или Username в таблице."""
        str_id = str(telegram_id)
        # 1. Поиск по точному Telegram ID
        if str_id in self.admins_by_tg_id:
            return self.admins_by_tg_id[str_id]
            
        # 2. Поиск по Telegram username (без @)
        if telegram_username:
            clean_uname = str(telegram_username).strip().lstrip('@').lower()
            if clean_uname in self.admins_by_username:
                return self.admins_by_username[clean_uname]
                
        # 3. Проверка через привязанный ник в БД staff.db
        linked_nick = db_get_linked_nick(telegram_id)
        if linked_nick and linked_nick.lower() in self.admins_by_nick:
            return self.admins_by_nick[linked_nick.lower()]
            
        return None

    def resolve_user_profile(self, telegram_id, telegram_username=None, first_name=None):
        """
        Возвращает профиль администратора.
        Для ID из permanent_access_ids доступ гарантирован всегда (даже при отсутствии в таблице).
        Для остальных — строго по таблице администрации.
        """
        adm = self.find_admin_for_telegram_user(telegram_id, telegram_username)
        if adm:
            return adm

        cfg = load_config()
        perm_ids = set(cfg.get("permanent_access_ids", [1399524277]))
        try:
            uid_int = int(telegram_id)
        except Exception:
            return None

        if uid_int in perm_ids:
            # Если для ID известен ник руководства, пробуем найти актуальную строку в таблице
            known_nick, known_role = PERMANENT_MANAGEMENT_PROFILES.get(
                uid_int,
                (first_name or f"Admin_{uid_int}", "Постоянный доступ (Руководство)"),
            )
            if known_nick.lower() in self.admins_by_nick:
                return self.admins_by_nick[known_nick.lower()]

            return {
                "nick": known_nick,
                "lvl": "∞",
                "role": known_role,
                "inactive": "-",
                "no_norm": "-",
                "norm_days": "-",
                "oral_rep": "0 из 2",
                "warn_rep": "0 из 2",
                "strict_rep": "0 из 3",
                "tokens": "-",
                "points": "-",
                "immune_warn": "-",
                "immune_rep": "-",
                "last_prom": "-",
                "appointed": "-",
                "days_on_post": None,
                "tg_username": (telegram_username or "-").lstrip("@"),
                "tg_id": str(uid_int),
                "is_permanent_fallback": True,
            }

        return None

    @staticmethod
    def _parse_float(val, default=0.0):
        try:
            s = str(val).replace(",", ".").strip()
            return float(s)
        except Exception:
            return default

    @staticmethod
    def _parse_ratio(val):
        """Парсит строки вида '1 из 3' или '2/3' в (current, max)."""
        s = str(val or "").strip().lower()
        for sep in (" из ", "/"):
            if sep in s:
                parts = s.split(sep, 1)
                try:
                    return int(float(parts[0].strip())), int(float(parts[1].strip()))
                except Exception:
                    return 0, 0
        try:
            return int(float(s)), 0
        except Exception:
            return 0, 0

    def get_all_admins_sorted(self):
        """Возвращает список всех администраторов, отсортированных по уровню и баллам."""
        items = [
            {**a, "is_management": is_management_role(a)}
            for a in self.admins_by_nick.values()
        ]
        items.sort(
            key=lambda a: (
                -self._parse_float(a.get("lvl"), 0),
                -self._parse_float(a.get("points"), 0),
                a.get("nick", "").lower(),
            )
        )
        return items

    def get_summary_stats(self, include_management_details: bool = True):
        """Сводная аналитика по составу администрации для Mini App.

        Для рядовых администраторов (ниже Зам. Куратора) возвращаются ТОЛЬКО
        общее количество администрации и Топ-5 по баллам (без чужой статистики).
        """
        all_admins = self.get_all_admins_sorted()
        top_points = sorted(
            all_admins,
            key=lambda a: -self._parse_float(a.get("points"), -1),
        )[:5]

        if not include_management_details:
            return {
                "total": len(all_admins),
                "top_points": [
                    {
                        "nick": a.get("nick", "Неизвестно"),
                        "points": a.get("points", "0"),
                        "points_num": self._parse_float(a.get("points"), 0),
                    }
                    for a in top_points
                ],
                "last_update_str": self.last_update_str,
            }

        seniors = 0
        with_reprimands = 0
        at_risk = []
        inactive_count = 0

        for a in all_admins:
            if is_management_role(a):
                seniors += 1

            o_cur, _ = self._parse_ratio(a.get("oral_rep"))
            w_cur, w_max = self._parse_ratio(a.get("warn_rep"))
            s_cur, s_max = self._parse_ratio(a.get("strict_rep"))

            if o_cur > 0 or w_cur > 0 or s_cur > 0:
                with_reprimands += 1
            if s_cur >= 2 or (s_max > 0 and s_cur >= s_max) or (w_max > 0 and w_cur >= w_max):
                at_risk.append({
                    "nick": a.get("nick", "Неизвестно"),
                    "lvl": a.get("lvl", "-"),
                    "role": a.get("role", "-"),
                    "strict_rep": a.get("strict_rep", "0/3"),
                    "warn_rep": a.get("warn_rep", "0/2"),
                    "oral_rep": a.get("oral_rep", "0/2"),
                })

            inact = str(a.get("inactive", "-")).strip()
            if inact not in ("", "-", "0", "Нет", "нет"):
                inactive_count += 1

        return {
            "total": len(all_admins),
            "seniors": seniors,
            "with_reprimands": with_reprimands,
            "inactive_count": inactive_count,
            "at_risk": at_risk,
            "top_points": [
                {
                    "nick": a.get("nick", "Неизвестно"),
                    "lvl": a.get("lvl", "-"),
                    "role": a.get("role", "-"),
                    "points": a.get("points", "0"),
                    "points_num": self._parse_float(a.get("points"), 0),
                    "tokens": a.get("tokens", "0"),
                }
                for a in top_points
            ],
            "last_update_str": self.last_update_str,
        }

    def search_by_nick(self, query):
        clean_q = query.strip().lower()
        if clean_q in self.admins_by_nick:
            return self.admins_by_nick[clean_q]
            
        # Partial match
        matches = [adm for n, adm in self.admins_by_nick.items() if clean_q in n]
        if len(matches) == 1:
            return matches[0]
        return None

    def format_card(self, adm):
        nick = html.escape(adm.get("nick", "Неизвестно"))
        lvl = html.escape(str(adm.get("lvl", "-")))
        role = html.escape(str(adm.get("role", "-")))
        
        appointed = html.escape(str(adm.get("appointed", "-")))
        last_prom = html.escape(str(adm.get("last_prom", "-")))
        prom_str = f"\n📈 <b>Последнее повышение:</b> {last_prom}" if last_prom and last_prom != '-' else ""
        
        points = html.escape(str(adm.get("points", "-")))
        tokens = html.escape(str(adm.get("tokens", "-")))
        norm_days = html.escape(str(adm.get("norm_days", "-")))
        
        oral = html.escape(str(adm.get("oral_rep", "0 из 2")))
        warn = html.escape(str(adm.get("warn_rep", "0 из 2")))
        strict = html.escape(str(adm.get("strict_rep", "0 из 3")))
        
        inactive = html.escape(str(adm.get("inactive", "-")))
        no_norm = html.escape(str(adm.get("no_norm", "-")))
        
        imm_warn = html.escape(str(adm.get("immune_warn", "-")))
        imm_rep = html.escape(str(adm.get("immune_rep", "-")))

        text = (
            f"📋 <b>Информация об администраторе:</b> <code>{nick}</code>\n\n"
            f"👤 <b>Должность:</b> {role} <b>({lvl} lvl)</b>\n"
            f"📅 <b>Дата назначения:</b> {appointed}{prom_str}\n\n"
            f"📊 <b>Дней с нормой:</b> <code>{norm_days}</code>\n"
            f"🏆 <b>Баллы:</b> <code>{points}</code>\n"
            f"⭐️ <b>Токены:</b> <code>{tokens}</code>\n"
            f"🏖 <b>Неактивы:</b> <code>{inactive}</code> | <b>Нет нормы:</b> <code>{no_norm}</code>\n\n"
            f"⚠️ <b>Наказания:</b>\n"
            f"• Устные предупреждения: <b>{oral}</b>\n"
            f"• Предупреждения: <b>{warn}</b>\n"
            f"• Выговоры: <b>{strict}</b>\n\n"
            f"🛡 <b>Иммунитеты:</b> Пред — <code>{imm_warn}</code> | Выговор — <code>{imm_rep}</code>"
        )
        return text

staff_mgr = StaffDataManager()
