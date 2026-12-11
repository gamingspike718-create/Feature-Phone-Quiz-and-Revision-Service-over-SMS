import json
import os
import random
import socket
import sqlite3
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("SMS_QUIZ_DB", BASE_DIR / "sms_quiz.db"))
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"
PHONE_TEMPLATE_PATH = BASE_DIR / "templates" / "phone.html"
GATEWAY_NOTICE = "Simulated SMS gateway: messages are stored locally in SQLite; no real carrier SMS is sent."


def connect_db():
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS learners (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL UNIQUE,
            difficulty TEXT NOT NULL DEFAULT 'beginner', points INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY, prompt TEXT NOT NULL, answer TEXT NOT NULL,
            difficulty TEXT NOT NULL DEFAULT 'beginner', topic TEXT NOT NULL DEFAULT 'General'
        );
        CREATE TABLE IF NOT EXISTS scheduled_quizzes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            question_id INTEGER NOT NULL REFERENCES questions(id),
            target_learner_ids_json TEXT,
            adaptive_match INTEGER NOT NULL DEFAULT 0,
            delay_ms INTEGER NOT NULL DEFAULT 250,
            fail_rate REAL NOT NULL DEFAULT 0.2,
            max_retries INTEGER NOT NULL DEFAULT 2,
            scheduled_for TEXT NOT NULL,
            deadline_at TEXT,
            status TEXT NOT NULL DEFAULT 'scheduled' CHECK(status IN ('scheduled','running','completed','cancelled','failed')),
            created_at TEXT NOT NULL,
            executed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS dispatches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            learner_id INTEGER NOT NULL REFERENCES learners(id),
            question_id INTEGER NOT NULL REFERENCES questions(id),
            scheduled_quiz_id INTEGER REFERENCES scheduled_quizzes(id),
            sms_text TEXT NOT NULL,
            char_count INTEGER NOT NULL,
            segment_count INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'sent',
            attempts INTEGER NOT NULL DEFAULT 1,
            sent_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dispatch_id INTEGER NOT NULL REFERENCES dispatches(id),
            learner_id INTEGER NOT NULL REFERENCES learners(id),
            answer_text TEXT NOT NULL,
            status TEXT NOT NULL,
            points_awarded INTEGER NOT NULL DEFAULT 0,
            is_late INTEGER NOT NULL DEFAULT 0,
            received_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS gateway_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dispatch_id INTEGER NOT NULL REFERENCES dispatches(id),
            attempt_number INTEGER NOT NULL,
            status TEXT NOT NULL,
            attempted_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_dispatches_schedule ON dispatches(scheduled_quiz_id);
        CREATE INDEX IF NOT EXISTS idx_dispatches_learner ON dispatches(learner_id, id DESC);
        CREATE INDEX IF NOT EXISTS idx_replies_dispatch ON replies(dispatch_id);
        """)
        if db.execute("SELECT COUNT(*) FROM learners").fetchone()[0] == 0:
            db.executemany("INSERT INTO learners(name,phone,difficulty) VALUES(?,?,?)", [
                ("Asha", "+10000000001", "beginner"), ("Ravi", "+10000000002", "intermediate"),
                ("Mina", "+10000000003", "beginner"), ("Leo", "+10000000004", "advanced")])
        if db.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 0:
            db.executemany("INSERT INTO questions(prompt,answer,difficulty,topic) VALUES(?,?,?,?)", [
                ("What is 7 + 5? Reply with the number.", "12", "beginner", "Math"),
                ("What is 9 x 6? Reply with the number.", "54", "intermediate", "Math"),
                ("A train travels 60 km in 1.5 hours. What is its speed in km/h?", "40", "advanced", "Math")])


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a valid ISO timestamp")
    value = value.strip()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field} must be a valid ISO timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def build_sms_text(question, learner=None):
    prefix = f"Hi {learner['name']}, " if learner else "Quiz: "
    text = prefix + question["prompt"]
    if len(text) > 160:
        text = text[:157] + "..."
    return text


def simulate_gateway_send(db, dispatch_id, delay_ms=250, fail_rate=0.2, max_retries=2):
    """Persist simulated delivery attempts; never contacts a carrier."""
    attempts = 0
    delivered = False
    while attempts <= max_retries:
        attempts += 1
        if delay_ms:
            time.sleep(delay_ms / 1000.0)
        delivered = random.random() >= fail_rate
        db.execute("INSERT INTO gateway_attempts(dispatch_id,attempt_number,status,attempted_at) VALUES(?,?,?,?)",
                   (dispatch_id, attempts, "sent" if delivered else "failed", now_iso()))
        if delivered:
            break
    db.execute("UPDATE dispatches SET status=?, attempts=? WHERE id=?",
               ("sent" if delivered else "failed", attempts, dispatch_id))
    return {"status": "sent" if delivered else "failed", "attempts": attempts}


def json_body(handler):
    try:
        size = int(handler.headers.get("Content-Length", "0"))
        return json.loads(handler.rfile.read(size) or b"{}")
    except (ValueError, json.JSONDecodeError):
        raise ValueError("Request body must be valid JSON")


def response(handler, data, status=200):
    payload = {"gateway_simulated": True, "gateway_notice": GATEWAY_NOTICE, **data}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def get_schedules(db):
    rows = db.execute("""SELECT s.*, q.prompt AS question_prompt, q.answer AS question_answer,
        q.difficulty AS question_difficulty, q.topic AS question_topic,
        COUNT(d.id) AS dispatch_count,
        SUM(CASE WHEN d.status='sent' THEN 1 ELSE 0 END) AS sent_count,
        SUM(CASE WHEN d.status='failed' THEN 1 ELSE 0 END) AS failed_count
        FROM scheduled_quizzes s JOIN questions q ON q.id=s.question_id
        LEFT JOIN dispatches d ON d.scheduled_quiz_id=s.id
        GROUP BY s.id ORDER BY s.scheduled_for DESC, s.id DESC""").fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["target_learner_ids"] = json.loads(item["target_learner_ids_json"]) if item["target_learner_ids_json"] else []
        except json.JSONDecodeError:
            item["target_learner_ids"] = []
        item["dispatch_counts"] = {"total": item.pop("dispatch_count") or 0,
                                   "sent": item.pop("sent_count") or 0,
                                   "failed": item.pop("failed_count") or 0}
        item["question"] = {"id": item["question_id"], "prompt": item.pop("question_prompt"),
                            "answer": item.pop("question_answer"), "difficulty": item.pop("question_difficulty"),
                            "topic": item.pop("question_topic")}
        out.append(item)
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        path = urlparse(self.path).path
        with connect_db() as db:
            if path == "/":
                raw = TEMPLATE_PATH.read_bytes()
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw); return
            if path == "/phone":
                raw = PHONE_TEMPLATE_PATH.read_bytes()
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw); return
            if path == "/api/demo-info":
                addresses={item[4][0] for item in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET)}
                addresses=sorted(address for address in addresses if not address.startswith("127."))
                port=self.server.server_address[1]
                return response(self, {"phone_urls":[f"http://{address}:{port}/phone" for address in addresses]})
            if path.startswith("/api/phone/"):
                try: learner_id = int(path.rsplit("/", 1)[1])
                except ValueError: return response(self, {"error":"Learner not found"}, 404)
                learner = db.execute("SELECT id,name,phone,difficulty,points FROM learners WHERE id=? AND active=1", (learner_id,)).fetchone()
                if not learner: return response(self, {"error":"Learner not found"}, 404)
                messages = db.execute("""SELECT d.id AS dispatch_id,d.sms_text,d.char_count,d.segment_count,d.status,d.sent_at,
                    q.prompt,q.topic,r.answer_text,r.status AS reply_status,r.points_awarded,r.is_late,r.received_at
                    FROM dispatches d JOIN questions q ON q.id=d.question_id
                    LEFT JOIN replies r ON r.dispatch_id=d.id
                    WHERE d.learner_id=? AND d.status='sent' ORDER BY d.id DESC,r.id DESC""", (learner_id,)).fetchall()
                return response(self, {"learner":dict(learner),"messages":[dict(x) for x in messages],"gateway":"simulated"})
            if path == "/api/teacher/notifications":
                rows=db.execute("""SELECT r.id AS reply_id,r.learner_id,l.name AS learner_name,
                    d.question_id,q.prompt AS question_prompt,q.answer AS expected_answer,
                    r.answer_text,r.status,r.points_awarded,r.is_late,r.received_at
                    FROM replies r JOIN learners l ON l.id=r.learner_id
                    JOIN dispatches d ON d.id=r.dispatch_id JOIN questions q ON q.id=d.question_id
                    ORDER BY r.id DESC LIMIT 20""").fetchall()
                notifications=[]
                for row in rows:
                    item=dict(row)
                    expected=item.pop("expected_answer")
                    item["is_correct"]=item["answer_text"].strip().casefold()==expected.strip().casefold()
                    item["expected_answer"]=expected
                    item["source"]="simulated learner phone"
                    notifications.append(item)
                return response(self,{"notifications":notifications,"gateway":"simulated"})
            if path == "/api/schedules":
                return response(self, {"schedules": get_schedules(db)})
            if path in ("/api/state", "/api/learners", "/api/questions", "/api/dispatches", "/api/replies", "/api/non-responders", "/api/failed-deliveries", "/api/inbox"):
                learners = [dict(x) for x in db.execute("SELECT * FROM learners WHERE active=1 ORDER BY id")]
                questions = [dict(x) for x in db.execute("SELECT id,prompt,difficulty,topic FROM questions ORDER BY id")]
                dispatches = [dict(x) for x in db.execute("SELECT d.*, l.name AS learner_name, q.prompt AS question_prompt FROM dispatches d JOIN learners l ON l.id=d.learner_id JOIN questions q ON q.id=d.question_id ORDER BY d.id DESC LIMIT 100")]
                replies = [dict(x) for x in db.execute("SELECT r.*,l.name AS learner_name FROM replies r JOIN learners l ON l.id=r.learner_id ORDER BY r.id DESC LIMIT 100")]
                nonresponders = [dict(x) for x in db.execute("SELECT l.id,l.name,l.phone FROM learners l WHERE l.active=1 AND NOT EXISTS (SELECT 1 FROM dispatches d LEFT JOIN replies r ON r.dispatch_id=d.id WHERE d.learner_id=l.id AND r.id IS NOT NULL) ORDER BY l.id")]
                failed = [x for x in dispatches if x["status"] == "failed"]
                inbox = [{"dispatch_id":x["id"],"learner_id":x["learner_id"],"learner_name":x["learner_name"],"text":x["sms_text"],"status":x["status"],"simulated":True} for x in dispatches]
                return response(self, {"learners":learners,"questions":questions,"dispatches":dispatches,"replies":replies,"non_responders":nonresponders,"failed_deliveries":failed,"inbox":inbox,"schedules":get_schedules(db)})
        return response(self, {"error":"Not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            data = json_body(self)
            with connect_db() as db:
                if path == "/api/learners":
                    return self.create_learner(db, data)
                if path == "/api/questions":
                    return self.create_question(db, data)
                if path == "/api/schedules":
                    return self.create_schedule(db, data)
                if path == "/api/schedules/run-due":
                    ids = [x[0] for x in db.execute("SELECT id FROM scheduled_quizzes WHERE status='scheduled' AND scheduled_for<=? ORDER BY scheduled_for,id", (now_iso(),))]
                    results = [self.run_schedule(db, sid) for sid in ids]
                    return response(self, {"summary":{"schedules_run":len(results),"dispatches":sum(x.get("dispatches",{}).get("total",0) for x in results),"results":results},"gateway":"simulated"})
                parts = path.strip("/").split("/")
                if len(parts) == 4 and parts[:2] == ["api", "schedules"] and parts[2].isdigit():
                    sid, action = int(parts[2]), parts[3]
                    row = db.execute("SELECT * FROM scheduled_quizzes WHERE id=?", (sid,)).fetchone()
                    if not row:
                        return response(self, {"error":"Schedule not found"}, 404)
                    if action == "run":
                        if row["status"] != "scheduled":
                            return response(self, {"error":"Only scheduled quizzes can be run"}, 400)
                        return response(self, self.run_schedule(db, sid))
                    if action == "cancel":
                        if row["status"] != "scheduled":
                            return response(self, {"error":"Only scheduled quizzes can be cancelled"}, 400)
                        db.execute("UPDATE scheduled_quizzes SET status='cancelled' WHERE id=?", (sid,))
                        return response(self, {"schedule_id":sid,"status":"cancelled","gateway":"simulated"})
                if path == "/api/reply":
                    return self.record_reply(db, data)
                if path == "/api/dispatch":
                    learner_id = int(data.get("learner_id")); question_id = int(data.get("question_id"))
                    row = db.execute("SELECT * FROM learners WHERE id=? AND active=1", (learner_id,)).fetchone()
                    q = db.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
                    if not row or not q: return response(self,{"error":"Learner or question not found"},404)
                    return response(self, self.dispatch_one(db, row, q), 201)
            return response(self, {"error":"Not found"}, 404)
        except ValueError as exc:
            return response(self, {"error":str(exc)}, 400)
        except Exception as exc:
            return response(self, {"error":"Unexpected server error", "detail":str(exc)}, 500)

    def create_learner(self, db, data):
        name=str(data.get("name") or "").strip()
        phone=str(data.get("phone") or "").strip()
        difficulty=str(data.get("difficulty") or "beginner").strip().lower()
        if not name: return response(self,{"error":"Learner name is required"},400)
        if len(name)>100: return response(self,{"error":"Learner name must be 100 characters or fewer"},400)
        if not phone: return response(self,{"error":"Phone number is required"},400)
        normalized="".join(ch for ch in phone if ch.isdigit() or ch=="+")
        digits="".join(ch for ch in normalized if ch.isdigit())
        if len(digits)<7 or len(digits)>15 or normalized.count("+")>1 or ("+" in normalized and not normalized.startswith("+")):
            return response(self,{"error":"Enter a valid phone number, including country code if needed"},400)
        if difficulty not in ("beginner","intermediate","advanced"):
            return response(self,{"error":"difficulty must be beginner, intermediate or advanced"},400)
        try:
            cur=db.execute("INSERT INTO learners(name,phone,difficulty) VALUES(?,?,?)",(name,normalized,difficulty))
        except sqlite3.IntegrityError:
            return response(self,{"error":"That phone number is already assigned to a learner"},409)
        return response(self,{"learner":{"id":cur.lastrowid,"name":name,"phone":normalized,"difficulty":difficulty,"points":0,"active":1},"gateway":"simulated"},201)

    def create_question(self, db, data):
        prompt=str(data.get("prompt") or "").strip()
        answer=str(data.get("answer") or "").strip()
        topic=str(data.get("topic") or "General").strip() or "General"
        difficulty=str(data.get("difficulty") or "beginner").strip().lower()
        if not prompt: return response(self,{"error":"Question prompt is required"},400)
        if not answer: return response(self,{"error":"Expected answer is required"},400)
        if len(prompt)>500: return response(self,{"error":"Question prompt must be 500 characters or fewer"},400)
        if difficulty not in ("beginner","intermediate","advanced"):
            return response(self,{"error":"difficulty must be beginner, intermediate or advanced"},400)
        cur=db.execute("INSERT INTO questions(prompt,answer,difficulty,topic) VALUES(?,?,?,?)",(prompt,answer,difficulty,topic[:80]))
        question={"id":cur.lastrowid,"prompt":prompt,"answer":answer,"difficulty":difficulty,"topic":topic[:80]}
        return response(self,{"question":question,"gateway":"simulated"},201)

    def create_schedule(self, db, data):
        try: qid = int(data.get("question_id"))
        except (TypeError, ValueError): return response(self,{"error":"question_id is required and must be an integer"},400)
        if not db.execute("SELECT 1 FROM questions WHERE id=?", (qid,)).fetchone(): return response(self,{"error":"Question not found"},404)
        try: scheduled = parse_iso(data.get("scheduled_for"), "scheduled_for")
        except ValueError as exc: return response(self,{"error":str(exc)},400)
        deadline = None
        if data.get("deadline_at"):
            try: deadline = parse_iso(data["deadline_at"], "deadline_at")
            except ValueError as exc: return response(self,{"error":str(exc)},400)
        try:
            delay = int(data.get("delay_ms",250)); rate = float(data.get("fail_rate",0.2)); retries = int(data.get("max_retries",2))
        except (TypeError, ValueError): return response(self,{"error":"delay_ms, fail_rate and max_retries must be numeric"},400)
        if delay < 0: return response(self,{"error":"delay_ms must be >= 0"},400)
        if not 0 <= rate <= 1: return response(self,{"error":"fail_rate must be between 0.0 and 1.0"},400)
        if retries < 0: return response(self,{"error":"max_retries must be >= 0"},400)
        targets = data.get("target_learner_ids")
        if targets in (None, [], ""): targets_json = None
        else:
            if not isinstance(targets,list): return response(self,{"error":"target_learner_ids must be a list"},400)
            try: targets = list(dict.fromkeys(int(x) for x in targets))
            except (TypeError,ValueError): return response(self,{"error":"target_learner_ids must contain learner IDs"},400)
            if not targets: targets_json = None
            else:
                marks=','.join('?' for _ in targets)
                found={x[0] for x in db.execute(f"SELECT id FROM learners WHERE active=1 AND id IN ({marks})",targets)}
                if found != set(targets): return response(self,{"error":"One or more target learners were not found"},404)
                targets_json=json.dumps(targets)
        title = str(data.get("title") or "").strip() or None
        adaptive = 1 if data.get("adaptive_match") else 0
        cur=db.execute("INSERT INTO scheduled_quizzes(title,question_id,target_learner_ids_json,adaptive_match,delay_ms,fail_rate,max_retries,scheduled_for,deadline_at,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,'scheduled',?)",
                       (title,qid,targets_json,adaptive,delay,rate,retries,scheduled,deadline,now_iso()))
        return response(self,{"schedule_id":cur.lastrowid,"status":"scheduled","schedule":next(x for x in get_schedules(db) if x["id"]==cur.lastrowid),"gateway":"simulated"},201)

    def dispatch_one(self, db, learner, question, schedule=None):
        text=build_sms_text(question,learner)
        cur=db.execute("INSERT INTO dispatches(learner_id,question_id,scheduled_quiz_id,sms_text,char_count,segment_count,status,attempts,sent_at) VALUES(?,?,?,?,?,?,?,0,?)",
                       (learner["id"],question["id"],schedule["id"] if schedule else None,text,len(text),max(1,(len(text)+159)//160),"pending",now_iso()))
        attempt=simulate_gateway_send(db,cur.lastrowid,schedule["delay_ms"] if schedule else 0,schedule["fail_rate"] if schedule else 0,schedule["max_retries"] if schedule else 0)
        return {"dispatch_id":cur.lastrowid,"learner_id":learner["id"],"learner_name":learner["name"],"status":attempt["status"],"attempts":attempt["attempts"],"char_count":len(text),"segment_count":max(1,(len(text)+159)//160)}

    def run_schedule(self, db, schedule_id):
        s=db.execute("SELECT * FROM scheduled_quizzes WHERE id=?",(schedule_id,)).fetchone()
        if not s or s["status"] != "scheduled": return {"schedule_id":schedule_id,"error":"Schedule is not runnable"}
        db.execute("UPDATE scheduled_quizzes SET status='running' WHERE id=?",(schedule_id,))
        try:
            q=db.execute("SELECT * FROM questions WHERE id=?",(s["question_id"],)).fetchone()
            targets=json.loads(s["target_learner_ids_json"]) if s["target_learner_ids_json"] else None
            learners=db.execute("SELECT * FROM learners WHERE active=1" + (" AND id IN ("+','.join('?' for _ in targets)+")" if targets else "") + " ORDER BY id",targets or []).fetchall()
            dispatched=[]
            for learner in learners:
                chosen=q
                if s["adaptive_match"]:
                    chosen=db.execute("SELECT * FROM questions ORDER BY CASE WHEN difficulty=? THEN 0 ELSE 1 END, ABS(id-?),id LIMIT 1",(learner["difficulty"],q["id"])).fetchone()
                dispatched.append(self.dispatch_one(db,learner,chosen,s))
            db.execute("UPDATE scheduled_quizzes SET status='completed',executed_at=? WHERE id=?",(now_iso(),schedule_id))
            return {"schedule_id":schedule_id,"status":"completed","dispatches":{"total":len(dispatched),"sent":sum(x["status"]=="sent" for x in dispatched),"failed":sum(x["status"]=="failed" for x in dispatched)},"results":dispatched,"gateway":"simulated"}
        except Exception:
            db.execute("UPDATE scheduled_quizzes SET status='failed',executed_at=? WHERE id=?",(now_iso(),schedule_id))
            return {"schedule_id":schedule_id,"status":"failed","error":"Unexpected error while dispatching scheduled quiz","gateway":"simulated"}

    def record_reply(self, db, data):
        try: learner_id=int(data.get("learner_id")); dispatch_id=int(data["dispatch_id"]) if data.get("dispatch_id") is not None else None
        except (TypeError,ValueError,KeyError): return response(self,{"error":"learner_id and a valid dispatch_id are required"},400)
        text=str(data.get("answer",data.get("answer_text",""))).strip()
        if not text:return response(self,{"error":"answer is required"},400)
        if dispatch_id is None:
            row=db.execute("SELECT * FROM dispatches WHERE learner_id=? ORDER BY id DESC LIMIT 1",(learner_id,)).fetchone()
        else: row=db.execute("SELECT * FROM dispatches WHERE id=? AND learner_id=?",(dispatch_id,learner_id)).fetchone()
        if not row:return response(self,{"error":"Dispatch not found for learner"},404)
        q=db.execute("SELECT * FROM questions WHERE id=?",(row["question_id"],)).fetchone()
        learner=db.execute("SELECT * FROM learners WHERE id=?",(learner_id,)).fetchone()
        late=False
        if row["scheduled_quiz_id"]:
            sched=db.execute("SELECT deadline_at FROM scheduled_quizzes WHERE id=?",(row["scheduled_quiz_id"],)).fetchone()
            if sched and sched["deadline_at"]: late=parse_iso(sched["deadline_at"],"deadline_at") < now_iso()
        correct=text.casefold()==q["answer"].strip().casefold()
        status="late" if late else ("correct" if correct else "incorrect")
        points=0 if late or not correct else 1
        db.execute("INSERT INTO replies(dispatch_id,learner_id,answer_text,status,points_awarded,is_late,received_at) VALUES(?,?,?,?,?,?,?)",(row["id"],learner_id,text,status,points,int(late),now_iso()))
        if points: db.execute("UPDATE learners SET points=points+? WHERE id=?",(points,learner_id))
        elif not late: db.execute("UPDATE learners SET difficulty='beginner' WHERE id=?",(learner_id,))
        return response(self,{"reply":{"dispatch_id":row["id"],"learner_id":learner_id,"status":status,"is_correct":correct,"points_awarded":points,"is_late":late,"answer_text":text},"gateway":"simulated"},201)


def main():
    init_db()
    host=os.environ.get("HOST","0.0.0.0"); port=int(os.environ.get("PORT","5000"))
    print("Feature-Phone SMS Quiz (simulated gateway)")
    print(f"Teacher console: http://127.0.0.1:{port}/")
    try:
        addresses={item[4][0] for item in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET)}
        for address in sorted(addresses):
            if not address.startswith("127."):
                print(f"Phone view on same Wi-Fi: http://{address}:{port}/phone?learner_id=1")
    except OSError:
        pass
    ThreadingHTTPServer((host,port),Handler).serve_forever()


if __name__ == "__main__":
    main()
