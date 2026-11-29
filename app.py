"""Follow-up and installment reminder bot (demo). stdlib + optional psycopg. WhatsApp Cloud API channel."""
import os, json, time, re, sqlite3, threading, urllib.request, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ENV = os.environ.get
VERIFY_TOKEN = ENV("VERIFY_TOKEN", "")
CRON_KEY = ENV("CRON_KEY", "")
WA_TOKEN = ENV("WA_TOKEN", "")
WA_PHONE_ID = ENV("WA_PHONE_ID", "")
OWNER_WA = ENV("OWNER_WA", "")          # owner's number, digits only; must be an allowed tester
GROQ_KEY = ENV("GROQ_API_KEY", "")
GEMINI_KEY = ENV("GEMINI_API_KEY", "")
FOLLOWUP_MIN = float(ENV("FOLLOWUP_MIN", "2"))     # demo: 2 minutes of silence
DRY_RUN = ENV("DRY_RUN", "") == "1"                # print instead of sending
FAKE_LLM = ENV("FAKE_LLM", "") == "1"
DB_PATH = ENV("DB_PATH", "/tmp/bot.db")
OUT = []                                            # dry-run outbox

SYSTEM = """أنت مساعد ذكاء اصطناعي لمركز تدريب تجريبي اسمه "مركز النجاح التجريبي" (بيانات العرض تجريبية).
اتكلم بالعامية المصرية بشكل مهذب ومختصر (جملتين أو تلاتة). اعترف إنك مساعد آلي لو اتسألت.
الكورسات التجريبية: إنجليزي محادثة (شهرين، 1200 جنيه)، أساسيات الكمبيوتر (شهر، 800 جنيه)، تصميم جرافيك (3 شهور، 2400 جنيه). التقسيط متاح على 3 دفعات.
ممنوع تعد بنتايج مضمونة أو تخترع أسعار أو مواعيد مش موجودة. لو العميل عاوز يشترك قوله إن موظف هيأكد معاه.
ارجع JSON فقط بالشكل: {"reply":"...","name":"اسم العميل لو قاله أو فاضي","course":"الكورس المهتم بيه أو فاضي","wants_to_subscribe":true/false}"""

# ---------- storage ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False); lock = threading.Lock()
db.executescript("""
CREATE TABLE IF NOT EXISTS leads(wa TEXT PRIMARY KEY, name TEXT, course TEXT, optin INT DEFAULT 0, stopped INT DEFAULT 0,
  subscribed INT DEFAULT 0, first_ts REAL, last_in REAL, last_out REAL, followups INT DEFAULT 0, replied_after_fu INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS msgs(id INTEGER PRIMARY KEY, wa TEXT, role TEXT, body TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS inst(id INTEGER PRIMARY KEY, wa TEXT, amount INT, due REAL, reminded INT DEFAULT 0, paid INT DEFAULT 0, paid_ts REAL);
CREATE TABLE IF NOT EXISTS seen(mid TEXT PRIMARY KEY);
""")
def q(sql, a=(), one=False):
    with lock:
        cur = db.execute(sql, a); db.commit()
        rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows

# ---------- channel ----------
def send_text(to, body):
    q("INSERT INTO msgs(wa,role,body,ts) VALUES(?,?,?,?)", (to, "bot", body, time.time()))
    q("UPDATE leads SET last_out=? WHERE wa=?", (time.time(), to))
    if DRY_RUN or not (WA_TOKEN and WA_PHONE_ID):
        OUT.append((to, body)); print("OUT", to, body); return {"dry": True}
    req = urllib.request.Request(f"https://graph.facebook.com/v21.0/{WA_PHONE_ID}/messages",
        data=json.dumps({"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": body}}).encode(),
        headers={"Authorization": "Bearer " + WA_TOKEN, "Content-Type": "application/json"})
    try:
        return json.load(urllib.request.urlopen(req, timeout=20))
    except Exception as e:
        print("send_fail", to, repr(e)); return {"error": str(e)}

# ---------- AI ----------
def post_json(url, payload, headers, timeout=25):
    r = urllib.request.Request(url, json.dumps(payload).encode(), headers)
    return json.load(urllib.request.urlopen(r, timeout=timeout))

def ask_ai(wa, text):
    if FAKE_LLM:
        return {"reply": "أهلا! كورس التصميم 3 شهور بـ2400 جنيه. اسمك إيه؟", "name": "", "course": "تصميم جرافيك" if "تصميم" in text else "", "wants_to_subscribe": "اشترك" in text}
    hist = q("SELECT role, body FROM msgs WHERE wa=? ORDER BY id DESC LIMIT 8", (wa,))[::-1]
    messages = [{"role": "system", "content": SYSTEM}] + [{"role": "assistant" if r == "bot" else "user", "content": b} for r, b in hist]
    err = None
    if GROQ_KEY:
        try:
            o = post_json("https://api.groq.com/openai/v1/chat/completions",
                {"model": "llama-3.3-70b-versatile", "messages": messages, "response_format": {"type": "json_object"}, "temperature": 0.4},
                {"Authorization": "Bearer " + GROQ_KEY, "Content-Type": "application/json", "User-Agent": "fu-bot/1"})
            return json.loads(o["choices"][0]["message"]["content"])
        except Exception as e: err = e; print("groq_fail", repr(e))
    if GEMINI_KEY:
        try:
            contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]} for m in messages[1:]]
            o = post_json(f"https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent?key={GEMINI_KEY}",
                {"systemInstruction": {"parts": [{"text": SYSTEM}]}, "contents": contents, "generationConfig": {"responseMimeType": "application/json"}},
                {"Content-Type": "application/json"})
            return json.loads(o["candidates"][0]["content"]["parts"][0]["text"])
        except Exception as e: err = e; print("gemini_fail", repr(e))
    return {"reply": "وصلتني رسالتك، ثواني وموظف هيرد عليك.", "name": "", "course": "", "wants_to_subscribe": False}

# ---------- conversation ----------
STOP = re.compile(r"^\s*(stop|unsubscribe|وقف|ايقاف|إيقاف|الغاء|إلغاء|كفاية)\s*$", re.I)
YES = re.compile(r"^\s*(نعم|اه|آه|أيوه|ايوه|اوكي|ok|yes|موافق)\s*$", re.I)
PAID = re.compile(r"(دفعت|سددت|تم الدفع|paid)", re.I)

def handle(wa, text):
    now = time.time()
    lead = q("SELECT * FROM leads WHERE wa=?", (wa,), one=True)
    if not lead:
        q("INSERT INTO leads(wa,first_ts,last_in) VALUES(?,?,?)", (wa, now, now))
    else:
        q("UPDATE leads SET last_in=?, replied_after_fu=CASE WHEN followups>0 THEN 1 ELSE replied_after_fu END WHERE wa=?", (now, wa))
    q("INSERT INTO msgs(wa,role,body,ts) VALUES(?,?,?,?)", (wa, "user", text, now))
    if wa == OWNER_WA and text.strip().startswith(("تقرير", "report")):
        return send_text(wa, report())
    if STOP.match(text):
        q("UPDATE leads SET stopped=1, optin=0 WHERE wa=?", (wa,))
        return send_text(wa, "تمام، وقفت كل الرسائل التلقائية. لو احتجت حاجة ابعتلي في أي وقت.")
    if text.strip().startswith(("/قسط", "/installment")):   # demo: create an installment due in 1 minute
        q("INSERT INTO inst(wa,amount,due) VALUES(?,?,?)", (wa, 800, now + 60))
        return send_text(wa, "تمام، سجلت قسط تجريبي 800 جنيه مستحق بعد دقيقة. هفكرك بيه، وارد بكلمة 'دفعت' لما تسدده.")
    if PAID.search(text):
        r = q("UPDATE inst SET paid=1, paid_ts=? WHERE wa=? AND paid=0", (now, wa))
        if q("SELECT 1 FROM inst WHERE wa=? AND paid=1", (wa,), one=True):
            return send_text(wa, "تمام، سجلت إن القسط اتدفع. شكرا ليك.")
    if YES.match(text) and q("SELECT 1 FROM msgs WHERE wa=? AND role='bot' AND body LIKE '%متابعة%' ORDER BY id DESC LIMIT 1", (wa,), one=True):
        q("UPDATE leads SET optin=1 WHERE wa=?", (wa,))
        return send_text(wa, "تمام، هبعتلك متابعة واحدة بس لو لسه محتاج تفاصيل. وتقدر تكتب 'وقف' في أي وقت.")
    a = ask_ai(wa, text)
    reply = str(a.get("reply") or "ثواني وموظف هيرد عليك.")
    if a.get("name"): q("UPDATE leads SET name=? WHERE wa=?", (a["name"], wa))
    if a.get("course"): q("UPDATE leads SET course=? WHERE wa=?", (a["course"], wa))
    if a.get("wants_to_subscribe"): q("UPDATE leads SET subscribed=1 WHERE wa=?", (wa,))
    lead = q("SELECT optin, followups FROM leads WHERE wa=?", (wa,), one=True)
    n = q("SELECT count(*) FROM msgs WHERE wa=? AND role='bot'", (wa,), one=True)[0]
    if not lead[0] and not q("SELECT 1 FROM msgs WHERE wa=? AND body LIKE '%متابعة%' AND role='bot'", (wa,), one=True):
        reply += "\n\nتحب أبعتلك متابعة لو محتاج تفاصيل بعدين؟ رد بـ 'نعم'. وتقدر توقفها بكلمة 'وقف'."
    send_text(wa, reply)

# ---------- scheduler ----------
def tick():
    now = time.time(); done = {"followups": 0, "reminders": 0}
    for wa, name, course in q("SELECT wa,name,course FROM leads WHERE optin=1 AND stopped=0 AND subscribed=0 AND followups=0 AND last_in<? AND last_in>?",
                              (now - FOLLOWUP_MIN * 60, now - 23 * 3600)):
        # last message from customer is older than the silence window and we have not followed up; inside the 24h window
        last_bot = q("SELECT ts FROM msgs WHERE wa=? AND role='bot' ORDER BY id DESC LIMIT 1", (wa,), one=True)
        txt = f"أهلا {name or ''}! كنت بسأل لو لسه مهتم بـ{course or 'الكورسات'}. أقدر أجاوب على أي سؤال أو أحجزلك مكان. لو مش عاوز متابعة اكتب 'وقف'."
        send_text(wa, txt.replace("  ", " "))
        q("UPDATE leads SET followups=1 WHERE wa=?", (wa,)); done["followups"] += 1
    for id_, wa, amt in q("SELECT i.id,i.wa,i.amount FROM inst i JOIN leads l ON l.wa=i.wa WHERE i.paid=0 AND i.reminded=0 AND i.due<? AND l.stopped=0 AND l.optin=1", (now,)):
        send_text(wa, f"تذكير ودي: قسط {amt} جنيه مستحق دلوقتي. لو سددته رد بكلمة 'دفعت'، ولو عندك مشكلة قولي. (للإيقاف اكتب 'وقف')")
        q("UPDATE inst SET reminded=1 WHERE id=?", (id_,)); done["reminders"] += 1
    return done

def report():
    c = lambda s: q(s, one=True)[0] or 0
    return ("تقرير المتابعة (تجريبي)\n"
        f"استفسارات جديدة: {c('SELECT count(*) FROM leads')}\n"
        f"عملاء وافقوا على المتابعة: {c('SELECT count(*) FROM leads WHERE optin=1')}\n"
        f"متابعات اتبعتت: {c('SELECT sum(followups) FROM leads')}\n"
        f"ردوا بعد المتابعة: {c('SELECT sum(replied_after_fu) FROM leads')}\n"
        f"اشتراكات: {c('SELECT count(*) FROM leads WHERE subscribed=1')}\n"
        f"أقساط مستحقة: {c('SELECT count(*) FROM inst WHERE due<'+str(time.time()))} | اتحصلت: {c('SELECT count(*) FROM inst WHERE paid=1')}\n"
        "ملحوظة: الأرقام دي من التجربة فقط، ومفيش وعد بنتايج.")

# ---------- http ----------
class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ct="text/plain; charset=utf-8"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urllib.parse.urlparse(self.path); p = urllib.parse.parse_qs(u.query)
        if u.path == "/health": return self._send(200, "ok")
        if u.path == "/webhook":
            if p.get("hub.verify_token", [""])[0] == VERIFY_TOKEN and VERIFY_TOKEN:
                return self._send(200, p.get("hub.challenge", [""])[0])
            return self._send(403, "forbidden")
        if u.path in ("/tick", "/report"):
            if not CRON_KEY or (p.get("key", [""])[0] != CRON_KEY and self.headers.get("X-Cron-Key", "") != CRON_KEY): return self._send(403, "forbidden")
            return self._send(200, json.dumps(tick()) if u.path == "/tick" else report())
        self._send(404, "not found")
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); raw = self.rfile.read(n)
        if urllib.parse.urlparse(self.path).path != "/webhook": return self._send(404, "not found")
        self._send(200, "ok")
        try:
            data = json.loads(raw)
            for e in data.get("entry", []):
                for ch in e.get("changes", []):
                    for m in ch.get("value", {}).get("messages", []) or []:
                        if m.get("type") != "text" or q("SELECT 1 FROM seen WHERE mid=?", (m["id"],), one=True): continue
                        q("INSERT INTO seen VALUES(?)", (m["id"],))
                        threading.Thread(target=handle, args=(m["from"], m["text"]["body"]), daemon=True).start()
        except Exception as ex: print("webhook_err", repr(ex))
    def log_message(self, *a): pass

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(ENV("PORT", "8080"))), H).serve_forever()
