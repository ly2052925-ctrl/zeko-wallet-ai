import csv
from datetime import date, datetime
import hashlib
from http import cookies
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import os
import sqlite3
from urllib.parse import parse_qs, quote
import uuid

DB_PATH = "zeko_wallet.db"
MIN_INCOME = 0.0
MAX_INCOME = 100000.0

CATEGORIES_LIST = [
    ("شراء", "طعام ومشروبات", "مطاعم، قهوة، بقالة، ومشتريات يومية"),
    ("شراء", "مواصلات ووقود", "وقود، تنقلات، أوبر، وصيانة"),
    ("شراء", "فواتير واشتراكات", "إنترنت، جوال، اشتراكات، وفواتير"),
    ("شراء", "تسوق ومشتريات", "ملابس، متاجر، وأغراض متنوعة"),
    ("تحويل صادر", "تحويلات مالية", "إرسال حوالات أو مبالغ لأشخاص"),
    ("تحويل وارد", "إيداع / تحويل وارد", "استلام مبالغ أو إيداعات إضافية"),
]


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS users (
        owner_id TEXT PRIMARY KEY,
        email TEXT,
        created_at TEXT NOT NULL
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS sessions (
        sid TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        logged_in INTEGER NOT NULL DEFAULT 0,
        stage TEXT NOT NULL DEFAULT 'auth',
        selected_tx_type TEXT NOT NULL DEFAULT 'شراء',
        selected_category TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id TEXT NOT NULL DEFAULT 'guest:default',
        tx_type TEXT NOT NULL,
        amount REAL NOT NULL,
        category TEXT NOT NULL,
        party TEXT NOT NULL,
        note TEXT,
        tx_date TEXT NOT NULL
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS user_settings (
        owner_id TEXT PRIMARY KEY,
        monthly_income REAL NOT NULL DEFAULT 0.0,
        expense_alert_limit REAL NOT NULL DEFAULT 0.0,
        daily_alert_limit REAL NOT NULL DEFAULT 0.0
    )
    """)
    conn.execute("""
    CREATE TABLE IF NOT EXISTS internal_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id TEXT NOT NULL DEFAULT 'guest:default',
        alert_kind TEXT NOT NULL,
        message TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """)
    sess_cols = [c[1] for c in conn.execute("PRAGMA table_info(sessions)").fetchall()]
    if "logged_in" not in sess_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN logged_in INTEGER NOT NULL DEFAULT 0")
    if "stage" not in sess_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN stage TEXT NOT NULL DEFAULT 'auth'")
    if "selected_tx_type" not in sess_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN selected_tx_type TEXT NOT NULL DEFAULT 'شراء'")
    if "selected_category" not in sess_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN selected_category TEXT NOT NULL DEFAULT ''")
    conn.commit()
    return conn


def normalize_email(raw_email: str) -> str:
    cleaned = raw_email.strip().lower()
    if "@" not in cleaned or "." not in cleaned.split("@")[-1] or len(cleaned) < 5:
        return ""
    return cleaned


def email_to_owner_id(email_addr: str) -> str:
    digest = hashlib.sha256(email_addr.encode("utf-8")).hexdigest()[:24]
    return f"email:{digest}"


def ensure_owner(conn, owner_id: str, email_addr: str = ""):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        INSERT OR IGNORE INTO users (owner_id, email, created_at)
        VALUES (?, ?, ?)
        """,
        (owner_id, email_addr or None, now_str),
    )
    if email_addr:
        conn.execute("UPDATE users SET email = ? WHERE owner_id = ?", (email_addr, owner_id))
    conn.execute(
        """
        INSERT OR IGNORE INTO user_settings (owner_id, monthly_income, expense_alert_limit, daily_alert_limit)
        VALUES (?, 0.0, 0.0, 0.0)
        """,
        (owner_id,),
    )
    conn.commit()


def get_session_state(conn, sid: str):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    row = conn.execute(
        "SELECT owner_id, logged_in, stage, selected_tx_type, selected_category FROM sessions WHERE sid = ?",
        (sid,),
    ).fetchone()
    if row:
        owner_id = row[0]
        ensure_owner(conn, owner_id)
        return {
            "owner_id": owner_id,
            "logged_in": bool(row[1]),
            "stage": row[2] or "auth",
            "selected_tx_type": row[3] or "شراء",
            "selected_category": row[4] or "",
        }
    guest_owner_id = f"guest:{sid}"
    ensure_owner(conn, guest_owner_id)
    conn.execute(
        """
        INSERT OR REPLACE INTO sessions (sid, owner_id, logged_in, stage, selected_tx_type, selected_category, created_at)
        VALUES (?, ?, 0, 'auth', 'شراء', '', ?)
        """,
        (sid, guest_owner_id, now_str),
    )
    conn.commit()
    return {
        "owner_id": guest_owner_id,
        "logged_in": False,
        "stage": "auth",
        "selected_tx_type": "شراء",
        "selected_category": "",
    }


def get_owner_label(conn, owner_id: str) -> str:
    row = conn.execute("SELECT email FROM users WHERE owner_id = ?", (owner_id,)).fetchone()
    if row and row[0]:
        return f"حساب: {row[0]}"
    return "وضع زائر (مستقل)"


def get_settings(conn, owner_id: str):
    ensure_owner(conn, owner_id)
    row = conn.execute(
        "SELECT monthly_income, expense_alert_limit, daily_alert_limit FROM user_settings WHERE owner_id = ?",
        (owner_id,),
    ).fetchone()
    inc = float(row[0]) if row and row[0] is not None else 0.0
    m_limit = float(row[1]) if row and row[1] is not None else 0.0
    d_limit = float(row[2]) if row and row[2] is not None else 0.0
    return min(max(inc, MIN_INCOME), MAX_INCOME), max(m_limit, 0.0), max(d_limit, 0.0)


def record_internal_alert(conn, owner_id: str, alert_kind: str, message: str):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    last = conn.execute(
        "SELECT message FROM internal_alerts WHERE owner_id = ? ORDER BY id DESC LIMIT 1",
        (owner_id,),
    ).fetchone()
    if not last or last[0] != message:
        conn.execute(
            "INSERT INTO internal_alerts (owner_id, alert_kind, message, created_at) VALUES (?, ?, ?, ?)",
            (owner_id, alert_kind, message, now_str),
        )
        conn.commit()


def ai_suggest_category(party: str, note: str, tx_type: str) -> str:
    text = f"{party} {note}".lower()
    if tx_type == "تحويل وارد":
        return "إيداع / تحويل وارد"
    if tx_type == "تحويل صادر":
        return "تحويلات مالية"
    rules = {
        "طعام ومشروبات": ["مطعم", "قهوة", "كافيه", "أكل", "وجبة", "بقالة", "سوبرماركت", "عصير", "شاي", "شيشة", "لاونج"],
        "مواصلات ووقود": ["بنزين", "وقود", "أوبر", "اوبر", "كريم", "تاكسي", "مواصلات", "سيارة", "شحن"],
        "فواتير واشتراكات": ["كهرباء", "ماء", "نت", "إنترنت", "انترنت", "اشتراك", "فاتورة", "جوال", "باقة"],
        "تسوق ومشتريات": ["متجر", "ملابس", "إلكترونيات", "الكترونيات", "طلب", "شراء"],
    }
    for cat, kws in rules.items():
        if any(k in text for k in kws):
            return cat
    return "مشتريات عامة"


def calc_totals(rows, monthly_income: float):
    today_str = str(date.today())
    purchases = sum(r[2] for r in rows if r[1] == "شراء")
    out_t = sum(r[2] for r in rows if r[1] == "تحويل صادر")
    in_t = sum(r[2] for r in rows if r[1] == "تحويل وارد")
    today_outflow = sum(r[2] for r in rows if r[1] in ("شراء", "تحويل صادر") and r[6] == today_str)
    outflow = purchases + out_t
    total_income = monthly_income + in_t
    remaining = total_income - outflow
    spent_pct = (outflow / total_income * 100.0) if total_income > 0 else 0.0
    return monthly_income, purchases, out_t, in_t, outflow, today_outflow, total_income, remaining, spent_pct


def ai_insights(rows, monthly_income: float, m_limit: float, d_limit: float):
    inc, purchases, out_t, in_t, outflow, today_outflow, total_income, remaining, spent_pct = calc_totals(rows, monthly_income)
    if d_limit > today_outflow:
        tips = [f"الحد اليومي ({d_limit:,.2f}) أعلى من صرف اليوم ({today_outflow:,.2f}) بفارق {d_limit - today_outflow:,.2f}."]
    else:
        tips = [f"صرف اليوم ({today_outflow:,.2f}) أعلى أو مساوٍ للحد اليومي ({d_limit:,.2f}) بفارق {today_outflow - d_limit:,.2f}."]
    if m_limit > 0 and outflow > m_limit:
        tips.append(f"تنبيه داخلي: إجمالي الصرف {outflow:,.2f} تجاوز الحد الشهري {m_limit:,.2f}.")
    if remaining < 0:
        tips.append(f"تنبيه عاجل: المصروفات تجاوزت المتاح بمقدار {abs(remaining):,.2f}.")
    else:
        tips.append(f"المتبقي الحالي في المحفظة: {remaining:,.2f} من أصل {total_income:,.2f}.")
    cats = {}
    for _, t, a, c, _, _, _ in rows:
        if t in ("شراء", "تحويل صادر"):
            cats[c] = cats.get(c, 0.0) + a
    if cats and outflow > 0:
        top_c, top_v = max(cats.items(), key=lambda x: x[1])
        tips.append(f"أعلى فئة صرف: {top_c} بمبلغ {top_v:,.2f} ({top_v / outflow * 100:.1f}%).")
    return tips


def ai_answer(q: str, rows, monthly_income: float, m_limit: float, d_limit: float) -> str:
    q = q.strip()
    if not q:
        return ""
    inc, purchases, out_t, in_t, outflow, today_outflow, total_income, remaining, spent_pct = calc_totals(rows, monthly_income)
    if any(w in q for w in ["يومي", "اليوم"]):
        return f"صرف اليوم {today_outflow:,.2f} والحد اليومي {d_limit:,.2f} (الفارق: {d_limit - today_outflow:,.2f})."
    if any(w in q for w in ["تنبيه", "حد", "تجاوز"]):
        return f"حد اليوم {d_limit:,.2f} وصرف اليوم {today_outflow:,.2f}، وإجمالي الصرف {outflow:,.2f}."
    if any(w in q for w in ["راتب", "دخل", "شهري"]):
        return f"الدخل الشهري المحدد حالياً {inc:,.2f} والإجمالي مع الواردات {total_income:,.2f}."
    if any(w in q for w in ["رصيد", "باقي", "معي", "متبقي"]):
        return f"المتبقي الحالي {remaining:,.2f} (نسبة الاستهلاك {spent_pct:.1f}%)."
    return f"صرف اليوم {today_outflow:,.2f}، الدخل الشهري {inc:,.2f}، والمتبقي {remaining:,.2f}."


def build_csv(rows, monthly_income: float, m_limit: float, d_limit: float) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["الدخل الشهري", f"{monthly_income:.2f}", "الحد اليومي", f"{d_limit:.2f}", "حد التنبيه", f"{m_limit:.2f}"])
    writer.writerow([])
    writer.writerow(["الرقم", "النوع", "المبلغ", "الفئة", "الجهة", "ملاحظة", "التاريخ"])
    for r in rows:
        writer.writerow([r[0], r[1], f"{r[2]:.2f}", r[3], r[4], r[5] or "", r[6]])
    return buf.getvalue()


def base_styles():
    return """
:root{--bg:#0b1120;--panel:#111827;--line:#334155;--text:#f8fafc;--muted:#94a3b8;--accent:#38bdf8;--btn:#0284c7}
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--text);margin:0;padding:16px;line-height:1.5}
.wrap{max-width:860px;margin:auto}
.top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;background:linear-gradient(135deg,#0f172a,#172554);border:1px solid #1e3a8a;padding:18px 20px;border-radius:16px;margin-bottom:14px}
.brand h1{margin:0;font-size:24px}
.brand p{margin:4px 0 0;color:#cbd5e1;font-size:13px}
.user-chip{display:inline-block;margin-top:8px;padding:4px 10px;border-radius:999px;background:#0f172a;border:1px solid #38bdf8;color:#7dd3fc;font-size:12px;font-weight:700}
.actions{display:flex;flex-wrap:wrap;gap:8px}
.btn{display:inline-block;text-decoration:none;background:var(--btn);color:#fff;padding:9px 14px;border-radius:10px;font-weight:700;font-size:13px;border:none;cursor:pointer}
.btn-sec{background:#334155}
.btn-warn{background:#b45309}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:14px}
.cat-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;margin-bottom:14px}
.card{background:var(--panel);border:1px solid var(--line);padding:14px;border-radius:14px}
.cat-card{background:var(--panel);border:1px solid var(--line);padding:16px;border-radius:14px;display:flex;flex-direction:column;justify-content:space-between;gap:10px}
.cat-card h3{margin:4px 0;font-size:16px;color:#f8fafc}
.cat-card p{margin:0;color:var(--muted);font-size:12px}
.tag{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;background:#1e293b;color:#7dd3fc}
.card .lbl{color:var(--muted);font-size:12px}
.card .val{font-size:20px;font-weight:800;margin-top:6px;color:var(--accent)}
.prog-box{background:var(--panel);border:1px solid var(--line);padding:14px 16px;border-radius:14px;margin-bottom:14px}
.prog-meta{display:flex;justify-content:space-between;font-size:13px;margin-bottom:8px}
.track{width:100%;height:12px;background:#0f172a;border-radius:999px;overflow:hidden;border:1px solid var(--line)}
.fill{height:100%}
.panel{background:var(--panel);border:1px solid var(--line);padding:16px 18px;border-radius:14px;margin-bottom:14px}
.panel h2{margin:0 0 12px;font-size:17px;border-bottom:1px solid #1e293b;padding-bottom:8px}
.row-2,.row-3{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px}
input,select{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:#0f172a;color:var(--text);font-size:14px;margin-top:6px}
label{font-size:12px;color:#cbd5e1;font-weight:600}
.submit-btn{width:100%;margin-top:10px;padding:11px;border-radius:10px;border:none;background:var(--btn);color:#fff;font-weight:700;font-size:14px;cursor:pointer}
.del{background:#dc2626;color:#fff;border:none;padding:6px 10px;border-radius:8px;font-size:12px;font-weight:700;cursor:pointer}
.ans{background:#082f49;border:1px solid #0284c7;padding:12px;border-radius:10px;margin-top:10px;font-size:14px}
.notice{background:#052e16;border:1px solid #16a34a;color:#bbf7d0;padding:10px 14px;border-radius:10px;margin-bottom:12px;font-size:13px}
.err{{background:#450a0a;border:1px solid #dc2626;color:#fecaca;padding:12px 14px;border-radius:10px;margin-bottom:12px;font-size:13px}}
.err{background:#450a0a;border:1px solid #dc2626;color:#fecaca;padding:12px 14px;border-radius:10px;margin-bottom:12px;font-size:13px}
.alert-row{background:#0f172a;border:1px solid #334155;padding:10px 12px;border-radius:10px;margin-bottom:8px;font-size:13px}
ul{margin:0;padding-right:20px}
li{margin-bottom:6px;font-size:14px}
.tbl-wrap{{overflow-x:auto}}
.tbl-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:10px 8px;border-bottom:1px solid #1e293b;text-align:right}
th{color:#cbd5e1;background:#0f172a;font-weight:700}
.badge{padding:3px 8px;border-radius:999px;font-size:11px;font-weight:700}
.b-buy{background:#1e3a8a;color:#93c5fd}
.b-out{background:#7c2d12;color:#fdba74}
.b-in{background:#14532d;color:#86efac}
.muted{color:var(--muted)}
.print-header{display:none}
@media print{
  body{background:#fff;color:#000;padding:0}
  .no-print,.actions,form,.prog-box{display:none !important}
  .print-header{display:block;margin-bottom:14px;border-bottom:2px solid #000;padding-bottom:8px}
  .wrap{max-width:100%}
  .card,.panel,.top,.cat-card{background:#fff;color:#000;border:1px solid #ccc;box-shadow:none}
  .card .val{color:#000}
  th{background:#f1f5f9;color:#000}
}
"""


def render_auth_page(owner_label: str, notice="", error=""):
    notice_html = f'<div class="notice">{notice}</div>' if notice else ""
    error_html = f'<div class="err">{error}</div>' if error else ""
    return f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<meta name="theme-color" content="#0b1120"/>
<link rel="manifest" href="/manifest.json"/>
<title>تسجيل الدخول — ZEKO WALLET AI</title>
<style>{base_styles()}</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div class="brand">
      <h1>ZEKO WALLET AI</h1>
      <p>الخطوة 1 من 3: تسجيل الدخول أو المتابعة كزائر مستقل (يبدأ من 0.00)</p>
      <span class="user-chip">{owner_label}</span>
    </div>
  </div>
  {notice_html}
  {error_html}
  <div class="panel">
    <h2>تسجيل الدخول بالبريد الإلكتروني</h2>
    <p class="muted">أدخل إيميلك لحفظ راتبك وحدودك وعملياتك باسم حسابك والعودة إليها في أي وقت.</p>
    <form method="POST" action="/login">
      <label>البريد الإلكتروني</label>
      <input type="email" name="email" placeholder="example@gmail.com" required/>
      <button type="submit" class="submit-btn">دخول بالإيميل والانتقال للأصناف</button>
    </form>
  </div>
  <div class="panel">
    <h2>أو المتابعة كزائر مستقل</h2>
    <p class="muted">ابدأ فوراً بصفحة مصفرة (0.00) خاصة بك دون تسجيل إيميل الآن، ويمكنك ربط إيميلك لاحقاً.</p>
    <form method="POST" action="/continue-guest">
      <button type="submit" class="btn btn-sec" style="width:100%;padding:11px;font-size:14px">دخول كزائر والانتقال للأصناف</button>
    </form>
  </div>
</div>
</body>
</html>"""


def render_categories_page(owner_id: str, owner_label: str, notice="", error=""):
    conn = get_conn()
    inc, m_limit, d_limit = get_settings(conn, owner_id)
    rows = conn.execute(
        "SELECT id, tx_type, amount, category, party, note, tx_date FROM transactions WHERE owner_id = ? ORDER BY id DESC",
        (owner_id,),
    ).fetchall()
    conn.close()
    _, _, _, _, outflow, today_outflow, _, remaining, _ = calc_totals(rows, inc)

    notice_html = f'<div class="notice">{notice}</div>' if notice else ""
    error_html = f'<div class="err">{error}</div>' if error else ""

    cards_html = ""
    for tx_type, cat_name, desc in CATEGORIES_LIST:
        cards_html += f"""
        <div class="cat-card">
          <div>
            <span class="tag">{tx_type}</span>
            <h3>{cat_name}</h3>
            <p>{desc}</p>
          </div>
          <form method="POST" action="/select-category" style="margin:0">
            <input type="hidden" name="tx_type" value="{tx_type}"/>
            <input type="hidden" name="category" value="{cat_name}"/>
            <button type="submit" class="btn" style="width:100%">اختيار هذا الصنف</button>
          </form>
        </div>
        """

    return f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<meta name="theme-color" content="#0b1120"/>
<link rel="manifest" href="/manifest.json"/>
<title>الأصناف — ZEKO WALLET AI</title>
<style>{base_styles()}</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div class="brand">
      <h1>ZEKO WALLET AI</h1>
      <p>الخطوة 2 من 3: اختر الصنف أو القسم الذي تريد البدء به</p>
      <span class="user-chip">{owner_label}</span>
    </div>
    <div class="actions">
      <form method="POST" action="/enter-app" style="margin:0">
        <button type="submit" class="btn">دخول المشروع الكامل</button>
      </form>
      <form method="POST" action="/logout" style="margin:0">
        <button type="submit" class="btn btn-sec">تبديل الحساب / خروج</button>
      </form>
    </div>
  </div>
  {notice_html}
  {error_html}
  <div class="grid">
    <div class="card"><div class="lbl">الدخل الشهري</div><div class="val">{inc:,.2f}</div></div>
    <div class="card"><div class="lbl">المتبقي الحالي</div><div class="val">{remaining:,.2f}</div></div>
    <div class="card"><div class="lbl">صرف اليوم / الحد اليومي</div><div class="val">{today_outflow:,.2f} / {d_limit:,.2f}</div></div>
    <div class="card"><div class="lbl">إجمالي المصروفات</div><div class="val">{outflow:,.2f}</div></div>
  </div>
  <div class="panel">
    <h2>الأصناف المتاحة</h2>
    <div class="cat-grid">{cards_html}</div>
  </div>
</div>
</body>
</html>"""


def render_app_page(
    owner_id: str,
    owner_label: str,
    selected_tx_type="شراء",
    selected_category="",
    question="",
    filter_type="الكل",
    search_q="",
    notice="",
    error="",
):
    conn = get_conn()
    inc, m_limit, d_limit = get_settings(conn, owner_id)
    all_rows = conn.execute(
        "SELECT id, tx_type, amount, category, party, note, tx_date FROM transactions WHERE owner_id = ? ORDER BY id DESC",
        (owner_id,),
    ).fetchall()
    alert_rows = conn.execute(
        "SELECT id, alert_kind, message, created_at FROM internal_alerts WHERE owner_id = ? ORDER BY id DESC LIMIT 15",
        (owner_id,),
    ).fetchall()
    conn.close()

    today_str = str(date.today())
    month_prefix = today_str[:7]
    inc, purchases, out_t, in_t, outflow, today_outflow, total_income, remaining, spent_pct = calc_totals(all_rows, inc)
    bar_width = min(max(spent_pct, 0.0), 100.0)
    bar_color = "#22c55e" if spent_pct < 60 else ("#f59e0b" if spent_pct < 85 else "#ef4444")

    filtered_rows = []
    for r in all_rows:
        _, t, a, c, p, n, d = r
        if filter_type != "الكل" and t != filter_type:
            continue
        blob = f"{t} {c} {p} {n or ''} {d}".lower()
        if search_q.strip() and search_q.strip().lower() not in blob:
            continue
        filtered_rows.append(r)

    tips_html = "".join(f"<li>{t}</li>" for t in ai_insights(all_rows, inc, m_limit, d_limit))
    ans = ai_answer(question, all_rows, inc, m_limit, d_limit)
    ans_html = f'<div class="ans">{ans}</div>' if ans else ""
    notice_html = f'<div class="notice">{notice}</div>' if notice else ""
    error_html = f'<div class="err">{error}</div>' if error else ""

    daily_exceeded = d_limit > 0 and today_outflow > d_limit
    monthly_exceeded = m_limit > 0 and outflow > m_limit

    alerts_lines = []
    if daily_exceeded:
        alerts_lines.append(
            f"<div><b>تنبيه داخلي — تجاوز الحد اليومي:</b> صرف اليوم <b>{today_outflow:,.2f}</b> أعلى من حدك اليومي (<b>{d_limit:,.2f}</b>).</div>"
        )
    if monthly_exceeded:
        alerts_lines.append(
            f"<div><b>تنبيه داخلي — ارتفاع المصروفات:</b> إجمالي الصرف <b>{outflow:,.2f}</b> تجاوز الحد الشهري (<b>{m_limit:,.2f}</b>).</div>"
        )
    over_alert_html = f'<div class="err">{"".join(alerts_lines)}</div>' if alerts_lines else ""

    if alert_rows:
        alerts_log_html = "".join(
            f'<div class="alert-row"><div><b>{kind}</b> — {msg}</div><small class="muted">{dt}</small></div>'
            for _, kind, msg, dt in alert_rows
        )
    else:
        alerts_log_html = '<p class="muted">لا توجد تنبيهات مسجلة داخل المشروع حالياً.</p>'

    rows_html = ""
    for r in filtered_rows:
        tid, t, a, c, p, n, d = r
        badge_cls = "b-buy" if t == "شراء" else ("b-out" if t == "تحويل صادر" else "b-in")
        rows_html += f"""
        <tr>
            <td><span class="badge {badge_cls}">{t}</span></td>
            <td><b>{a:,.2f}</b></td>
            <td>{c}</td>
            <td>{p}</td>
            <td>{n or "-"}</td>
            <td>{d}</td>
            <td class="no-print">
                <form method="POST" action="/delete" style="margin:0">
                    <input type="hidden" name="id" value="{tid}"/>
                    <button type="submit" class="del">حذف</button>
                </form>
            </td>
        </tr>
        """
    if not rows_html:
        rows_html = '<tr><td colspan="7" class="muted" style="text-align:center;padding:18px">لا توجد عمليات مطابقة.</td></tr>'

    return f"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<meta name="theme-color" content="#0b1120"/>
<link rel="manifest" href="/manifest.json"/>
<title>ZEKO WALLET AI</title>
<style>{base_styles()}</style>
</head>
<body>
<div class="wrap">
  <div class="print-header">
    <h2>تقرير محفظة ZEKO WALLET AI</h2>
    <div>المستخدم: {owner_label} | الدخل الشهري: {inc:,.2f} | الحد اليومي: {d_limit:,.2f} | صرف اليوم: {today_outflow:,.2f} | المتبقي: {remaining:,.2f} | التاريخ: {date.today()}</div>
  </div>
  <div class="top">
    <div class="brand">
      <h1>ZEKO WALLET AI</h1>
      <p>الخطوة 3 من 3: لوحة المشروع الكاملة — بياناتك محفوظة لوحدك</p>
      <span class="user-chip">{owner_label}</span>
    </div>
    <div class="actions no-print">
      <form method="POST" action="/go-categories" style="margin:0">
        <button type="submit" class="btn">الأصناف</button>
      </form>
      <form method="POST" action="/logout" style="margin:0">
        <button type="submit" class="btn btn-sec">خروج</button>
      </form>
      <form method="POST" action="/reset-session" style="margin:0">
        <button type="submit" class="btn btn-warn">بدء من جديد (0.00)</button>
      </form>
      <button type="button" class="btn" onclick="window.print()">طباعة التقرير</button>
      <a class="btn btn-sec" href="/export.csv">تصدير CSV</a>
    </div>
  </div>
  {notice_html}
  {error_html}
  {over_alert_html}
  <div class="grid">
    <div class="card"><div class="lbl">الدخل / الراتب الشهري</div><div class="val">{inc:,.2f}</div></div>
    <div class="card"><div class="lbl">المتبقي الحالي</div><div class="val">{remaining:,.2f}</div></div>
    <div class="card"><div class="lbl">صرف اليوم / حدك اليومي</div><div class="val">{today_outflow:,.2f} / {d_limit:,.2f}</div></div>
    <div class="card"><div class="lbl">إجمالي المصروفات</div><div class="val">{outflow:,.2f}</div></div>
  </div>
  <div class="prog-box">
    <div class="prog-meta">
      <span>نسبة استهلاك الدخل: <b>{spent_pct:.1f}%</b></span>
      <span>المصروف: <b>{outflow:,.2f}</b> / الدخل: <b>{inc:,.2f}</b></span>
    </div>
    <div class="track"><div class="fill" style="width:{bar_width:.1f}%;background:{bar_color}"></div></div>
  </div>
  <div class="panel no-print">
    <h2>إعدادات الدخل الشهري والحد اليومي</h2>
    <form method="POST" action="/settings">
      <div class="row-3">
        <div>
          <label>الدخل الشهري (0 إلى 100,000)</label>
          <input type="number" step="0.01" min="0" max="100000" name="monthly_income" value="{inc:.2f}" required/>
        </div>
        <div>
          <label>الحد اليومي للمصروفات</label>
          <input type="number" step="0.01" min="0" name="daily_alert_limit" value="{d_limit:.2f}" required/>
        </div>
        <div>
          <label>حد التنبيه العام للمصروفات</label>
          <input type="number" step="0.01" min="0" name="expense_alert_limit" value="{m_limit:.2f}" required/>
        </div>
      </div>
      <button type="submit" class="submit-btn">حفظ الإعدادات</button>
    </form>
  </div>
  <div class="panel">
    <h2>سجل التنبيهات الداخلية للتطبيق</h2>
    {alerts_log_html}
    <form method="POST" action="/clear-alerts" class="no-print" style="margin-top:8px">
      <button type="submit" class="btn btn-sec">مسح سجل التنبيهات</button>
    </form>
  </div>
  <div class="panel">
    <h2>أداة الذكاء الاصطناعي والتحليل</h2>
    <ul>{tips_html}</ul>
    <form method="GET" action="/" class="no-print" style="margin-top:12px">
      <input type="hidden" name="type" value="{filter_type}"/>
      <input type="hidden" name="s" value="{search_q}"/>
      <label>اسأل المساعد الذكي</label>
      <input name="q" value="{question}" placeholder="مثال: كم باقي من حدي اليومي اليوم؟"/>
      <button type="submit" class="submit-btn">اسأل الذكاء الاصطناعي</button>
    </form>
    {ans_html}
  </div>
  <div class="panel no-print">
    <h2>تسجيل عملية جديدة</h2>
    <form method="POST" action="/add">
      <div class="row-2">
        <div>
          <label>نوع العملية</label>
          <select name="tx_type">
            <option value="شراء" {"selected" if selected_tx_type == "شراء" else ""}>شراء</option>
            <option value="تحويل صادر" {"selected" if selected_tx_type == "تحويل صادر" else ""}>تحويل صادر</option>
            <option value="تحويل وارد" {"selected" if selected_tx_type == "تحويل وارد" else ""}>تحويل وارد</option>
          </select>
        </div>
        <div>
          <label>المبلغ</label>
          <input type="number" step="0.01" min="0.01" name="amount" required/>
        </div>
      </div>
      <div class="row-2">
        <div>
          <label>الجهة / المستلم</label>
          <input name="party" placeholder="مثال: متجر، قهوة، أو اسم الشخص"/>
        </div>
        <div>
          <label>الفئة</label>
          <input name="category" value="{selected_category}" placeholder="اتركها فارغة للتصنيف الذكي"/>
        </div>
      </div>
      <div class="row-2">
        <div>
          <label>ملاحظة</label>
          <input name="note" placeholder="تفاصيل إضافية"/>
        </div>
        <div>
          <label>التاريخ</label>
          <input type="date" name="tx_date" value="{date.today()}"/>
        </div>
      </div>
      <button type="submit" class="submit-btn">حفظ العملية</button>
    </form>
  </div>
  <div class="panel">
    <h2>سجل العمليات</h2>
    <div class="actions no-print" style="margin-bottom:12px">
      <form method="POST" action="/clear-day" style="margin:0">
        <button type="submit" class="btn btn-warn">مسح عمليات اليوم ({today_str})</button>
      </form>
      <form method="POST" action="/clear-month" style="margin:0">
        <button type="submit" class="del" style="padding:9px 14px;font-size:13px">مسح عمليات الشهر ({month_prefix})</button>
      </form>
    </div>
    <form method="GET" action="/" class="row-2 no-print" style="margin-bottom:12px">
      <div>
        <label>تصفية حسب النوع</label>
        <select name="type">
          <option value="الكل" {"selected" if filter_type == "الكل" else ""}>الكل</option>
          <option value="شراء" {"selected" if filter_type == "شراء" else ""}>شراء</option>
          <option value="تحويل صادر" {"selected" if filter_type == "تحويل صادر" else ""}>تحويل صادر</option>
          <option value="تحويل وارد" {"selected" if filter_type == "تحويل وارد" else ""}>تحويل وارد</option>
        </select>
      </div>
      <div>
        <label>بحث</label>
        <input name="s" value="{search_q}" placeholder="ابحث في الفئة أو الجهة أو الملاحظات..."/>
      </div>
      <div style="grid-column:1/-1">
        <button type="submit" class="submit-btn">تطبيق التصفية</button>
      </div>
    </form>
    <div class="tbl-wrap">
      <table>
        <thead>
          <tr>
            <th>النوع</th>
            <th>المبلغ</th>
            <th>الفئة</th>
            <th>الجهة</th>
            <th>ملاحظة</th>
            <th>التاريخ</th>
            <th class="no-print">إجراء</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
    </div>
  </div>
</div>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def get_or_create_sid(self):
        raw_cookie = self.headers.get("Cookie", "")
        jar = cookies.SimpleCookie()
        if raw_cookie:
            try:
                jar.load(raw_cookie)
            except cookies.CookieError:
                pass
        if "zeko_sid" in jar and jar["zeko_sid"].value:
            return jar["zeko_sid"].value, False
        return uuid.uuid4().hex, True

    def make_cookie_header(self, sid: str):
        return f"zeko_sid={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000"

    def do_GET(self):
        sid, is_new = self.get_or_create_sid()
        path_only = self.path.split("?", 1)[0]
        qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}

        conn = get_conn()
        state = get_session_state(conn, sid)
        owner_id = state["owner_id"]
        owner_label = get_owner_label(conn, owner_id)

        if path_only == "/manifest.json":
            conn.close()
            svg_icon = (
                "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 192 192'>"
                "<rect width='192' height='192' rx='36' fill='#0b1120'/>"
                "<text x='96' y='118' font-size='76' text-anchor='middle' fill='#38bdf8' font-family='sans-serif' font-weight='bold'>ZW</text>"
                "</svg>"
            )
            icon_uri = "data:image/svg+xml;charset=utf-8," + quote(svg_icon)
            manifest_json = (
                '{"name":"ZEKO WALLET AI","short_name":"ZEKO WALLET","start_url":"/",'
                '"scope":"/","display":"standalone","background_color":"#0b1120",'
                f'"theme_color":"#0b1120","icons":[{{"src":"{icon_uri}","sizes":"192x192 512x512","type":"image/svg+xml"}}]}}'
            ).encode("utf-8")
            self.send_response(200)
            if is_new:
                self.send_header("Set-Cookie", self.make_cookie_header(sid))
            self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
            self.send_header("Content-Length", str(len(manifest_json)))
            self.end_headers()
            self.wfile.write(manifest_json)
            return

        if path_only == "/export.csv":
            inc, m_limit, d_limit = get_settings(conn, owner_id)
            rows = conn.execute(
                "SELECT id, tx_type, amount, category, party, note, tx_date FROM transactions WHERE owner_id = ? ORDER BY id DESC",
                (owner_id,),
            ).fetchall()
            conn.close()
            csv_bytes = ("\ufeff" + build_csv(rows, inc, m_limit, d_limit)).encode("utf-8")
            self.send_response(200)
            if is_new:
                self.send_header("Set-Cookie", self.make_cookie_header(sid))
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", "attachment; filename=zeko_wallet_report.csv")
            self.send_header("Content-Length", str(len(csv_bytes)))
            self.end_headers()
            self.wfile.write(csv_bytes)
            return

        conn.close()
        notice_val = qs.get("notice", [""])[0]
        error_val = qs.get("error", [""])[0]

        if not state["logged_in"] and state["stage"] == "auth":
            html_str = render_auth_page(owner_label, notice_val, error_val)
        elif state["stage"] == "categories":
            html_str = render_categories_page(owner_id, owner_label, notice_val, error_val)
        else:
            html_str = render_app_page(
                owner_id,
                owner_label,
                state["selected_tx_type"],
                state["selected_category"],
                qs.get("q", [""])[0],
                qs.get("type", ["الكل"])[0],
                qs.get("s", [""])[0],
                notice_val,
                error_val,
            )

        html = html_str.encode("utf-8")
        self.send_response(200)
        if is_new:
            self.send_header("Set-Cookie", self.make_cookie_header(sid))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def do_POST(self):
        sid, _ = self.get_or_create_sid()
        length = int(self.headers.get("Content-Length", 0))
        data = parse_qs(self.rfile.read(length).decode("utf-8"))
        conn = get_conn()
        state = get_session_state(conn, sid)
        owner_id = state["owner_id"]
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        redirect_url = "/"
        set_cookie_sid = sid

        if self.path == "/login":
            raw_email = data.get("email", [""])[0]
            email_addr = normalize_email(raw_email)
            if not email_addr:
                redirect_url = "/?error=" + quote("أدخل بريد إلكتروني صحيح")
            else:
                target_owner_id = email_to_owner_id(email_addr)
                existing_user = conn.execute(
                    "SELECT owner_id FROM users WHERE owner_id = ?", (target_owner_id,)
                ).fetchone()
                ensure_owner(conn, target_owner_id, email_addr)

                if not existing_user and owner_id.startswith("guest:"):
                    conn.execute(
                        "UPDATE transactions SET owner_id = ? WHERE owner_id = ?",
                        (target_owner_id, owner_id),
                    )
                    conn.execute(
                        "UPDATE internal_alerts SET owner_id = ? WHERE owner_id = ?",
                        (target_owner_id, owner_id),
                    )
                    old_set = conn.execute(
                        "SELECT monthly_income, expense_alert_limit, daily_alert_limit FROM user_settings WHERE owner_id = ?",
                        (owner_id,),
                    ).fetchone()
                    if old_set:
                        conn.execute(
                            """
                            UPDATE user_settings
                            SET monthly_income = ?, expense_alert_limit = ?, daily_alert_limit = ?
                            WHERE owner_id = ?
                            """,
                            (old_set[0], old_set[1], old_set[2], target_owner_id),
                        )

                conn.execute(
                    """
                    UPDATE sessions
                    SET owner_id = ?, logged_in = 1, stage = 'categories', created_at = ?
                    WHERE sid = ?
                    """,
                    (target_owner_id, now_str, sid),
                )
                conn.commit()
                redirect_url = "/?notice=" + quote(f"تم الدخول بحساب {email_addr} — اختر الصنف")

        elif self.path == "/continue-guest":
            conn.execute(
                "UPDATE sessions SET logged_in = 1, stage = 'categories' WHERE sid = ?",
                (sid,),
            )
            conn.commit()
            redirect_url = "/?notice=" + quote("تم الدخول كزائر مستقل — اختر الصنف")

        elif self.path == "/select-category":
            tx_type = data.get("tx_type", ["شراء"])[0]
            category = data.get("category", [""])[0]
            conn.execute(
                "UPDATE sessions SET stage = 'app', selected_tx_type = ?, selected_category = ? WHERE sid = ?",
                (tx_type, category, sid),
            )
            conn.commit()
            redirect_url = "/?notice=" + quote(f"تم اختيار الصنف: {category}")

        elif self.path == "/enter-app":
            conn.execute("UPDATE sessions SET stage = 'app' WHERE sid = ?", (sid,))
            conn.commit()

        elif self.path == "/go-categories":
            conn.execute("UPDATE sessions SET stage = 'categories' WHERE sid = ?", (sid,))
            conn.commit()

        elif self.path == "/logout":
            new_sid = uuid.uuid4().hex
            new_guest_id = f"guest:{new_sid}"
            ensure_owner(conn, new_guest_id)
            conn.execute(
                """
                INSERT OR REPLACE INTO sessions (sid, owner_id, logged_in, stage, selected_tx_type, selected_category, created_at)
                VALUES (?, ?, 0, 'auth', 'شراء', '', ?)
                """,
                (new_sid, new_guest_id, now_str),
            )
            conn.commit()
            set_cookie_sid = new_sid
            redirect_url = "/?notice=" + quote("تم تسجيل الخروج وبدء جلسة جديدة (0.00)")

        elif self.path == "/reset-session":
            conn.execute("DELETE FROM transactions WHERE owner_id = ?", (owner_id,))
            conn.execute("DELETE FROM internal_alerts WHERE owner_id = ?", (owner_id,))
            conn.execute(
                """
                UPDATE user_settings
                SET monthly_income = 0.0, expense_alert_limit = 0.0, daily_alert_limit = 0.0
                WHERE owner_id = ?
                """,
                (owner_id,),
            )
            conn.commit()
            redirect_url = "/?notice=" + quote("تم التصفير والبدء من جديد (0.00)")

        elif self.path == "/settings":
            try:
                inc_val = float(data.get("monthly_income", ["0"])[0].strip())
                d_val = float(data.get("daily_alert_limit", ["0"])[0].strip())
                m_val = float(data.get("expense_alert_limit", ["0"])[0].strip())
                if MIN_INCOME <= inc_val <= MAX_INCOME and d_val >= 0 and m_val >= 0:
                    conn.execute(
                        """
                        UPDATE user_settings
                        SET monthly_income = ?, daily_alert_limit = ?, expense_alert_limit = ?
                        WHERE owner_id = ?
                        """,
                        (inc_val, d_val, m_val, owner_id),
                    )
                    conn.commit()
                    redirect_url = "/?notice=" + quote("تم حفظ الإعدادات")
                else:
                    redirect_url = "/?error=" + quote("تأكد من قيم الدخل والحدود")
            except ValueError:
                redirect_url = "/?error=" + quote("قيم غير صالحة")

        elif self.path == "/add":
            tx_type = data.get("tx_type", ["شراء"])[0]
            try:
                amount = float(data.get("amount", ["0"])[0] or 0)
            except ValueError:
                amount = 0.0
            party = data.get("party", ["غير محدد"])[0].strip() or "غير محدد"
            note = data.get("note", [""])[0].strip()
            cat_in = data.get("category", [""])[0].strip()
            category = cat_in or ai_suggest_category(party, note, tx_type)
            tx_date = data.get("tx_date", [str(date.today())])[0]
            if amount > 0:
                conn.execute(
                    "INSERT INTO transactions (owner_id, tx_type, amount, category, party, note, tx_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (owner_id, tx_type, amount, category, party, note, tx_date),
                )
                conn.commit()
                inc_val, m_val, d_val = get_settings(conn, owner_id)
                rows = conn.execute(
                    "SELECT id, tx_type, amount, category, party, note, tx_date FROM transactions WHERE owner_id = ?",
                    (owner_id,),
                ).fetchall()
                _, _, _, _, outflow, today_outflow, _, remaining, _ = calc_totals(rows, inc_val)
                if tx_type in ("شراء", "تحويل صادر"):
                    if d_val > 0 and today_outflow > d_val:
                        record_internal_alert(
                            conn,
                            owner_id,
                            "حد يومي",
                            f"صرف اليوم ({today_outflow:,.2f}) تجاوز الحد اليومي ({d_val:,.2f})؛ المتبقي {remaining:,.2f}.",
                        )
                    if m_val > 0 and outflow > m_val:
                        record_internal_alert(
                            conn,
                            owner_id,
                            "حد شهري",
                            f"إجمالي المصروفات ({outflow:,.2f}) تجاوز الحد الشهري ({m_val:,.2f}).",
                        )
                redirect_url = "/?notice=" + quote("تمت إضافة العملية")

        elif self.path == "/delete":
            tid = data.get("id", [""])[0]
            if tid.isdigit():
                conn.execute("DELETE FROM transactions WHERE id = ? AND owner_id = ?", (int(tid), owner_id))
                conn.commit()
                redirect_url = "/?notice=" + quote("تم حذف العملية")

        elif self.path == "/clear-day":
            today_str = str(date.today())
            conn.execute("DELETE FROM transactions WHERE tx_date = ? AND owner_id = ?", (today_str, owner_id))
            conn.commit()
            redirect_url = "/?notice=" + quote("تم مسح عمليات اليوم")

        elif self.path == "/clear-month":
            month_prefix = f"{str(date.today())[:7]}%"
            conn.execute("DELETE FROM transactions WHERE tx_date LIKE ? AND owner_id = ?", (month_prefix, owner_id))
            conn.commit()
            redirect_url = "/?notice=" + quote("تم مسح عمليات الشهر")

        elif self.path == "/clear-alerts":
            conn.execute("DELETE FROM internal_alerts WHERE owner_id = ?", (owner_id,))
            conn.commit()
            redirect_url = "/?notice=" + quote("تم مسح سجل التنبيهات")

        conn.close()
        self.send_response(303)
        self.send_header("Set-Cookie", self.make_cookie_header(set_cookie_sid))
        self.send_header("Location", redirect_url)
        self.end_headers()

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"ZEKO WALLET AI running on port {port}")
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
