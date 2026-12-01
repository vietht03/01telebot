"""RAG: tài liệu (PDF/txt/md) + dữ liệu điểm danh -> trả lời bằng Claude."""
import re
import sqlite3
import datetime as dt
from pathlib import Path

import os
from zoneinfo import ZoneInfo
from pypdf import PdfReader

TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh"))

MODEL = "claude-opus-5-5"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

db = sqlite3.connect("attendance.db", check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS members(user_id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, slot TEXT, opened_at TEXT);
CREATE TABLE IF NOT EXISTS checkins(session_id INTEGER, user_id INTEGER, at TEXT, PRIMARY KEY(session_id, user_id));
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
    source, text, tokenize='unicode61 remove_diacritics 2');
""")

db.executescript("""
CREATE TABLE IF NOT EXISTS seen(key TEXT PRIMARY KEY, val TEXT);
CREATE TABLE IF NOT EXISTS activity(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, text TEXT);
""")

db.execute("CREATE TABLE IF NOT EXISTS memory(key TEXT PRIMARY KEY, fact TEXT, updated TEXT)")  # bộ nhớ dài hạn
db.execute("CREATE TABLE IF NOT EXISTS chat_turns(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, q TEXT, a TEXT)")  # bộ nhớ ngắn hạn
db.execute("CREATE TABLE IF NOT EXISTS kt_posts(src TEXT PRIMARY KEY, week TEXT, at TEXT, rows TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS mana_posts(src TEXT PRIMARY KEY, day TEXT, at TEXT, rows TEXT)")

CHUNK, OVERLAP = 900, 150


# ---------- nhật ký hoạt động: mọi tin bot đã gửi, để trả lời "hôm nay bot có gửi ... lúc mấy giờ" ----------
def log_event(kind: str, text: str):
    first = re.sub(r"\s+", " ", text).strip()[:220]
    db.execute("INSERT INTO activity(at, kind, text) VALUES(?,?,?)",
               (dt.datetime.now(TZ).isoformat(timespec="seconds"), kind, first))
    db.commit()


def paused() -> bool:
    row = db.execute("SELECT val FROM seen WHERE key='paused'").fetchone()
    return bool(row and row[0] == "on")


def set_schedule(key: str, text: str):
    db.execute("INSERT OR REPLACE INTO seen VALUES(?,?)", (key, text))
    db.commit()


def schedule_text() -> str:
    rows = db.execute("SELECT val FROM seen WHERE key IN ('schedule_bot','schedule_reader') ORDER BY key").fetchall()
    return "\n".join(r[0] for r in rows) or "(chưa có lịch)"


# ---------- lịch sử Mana theo thời điểm: mỗi bài trong nhóm là 1 mốc, trạng thái = gộp các bài đến mốc đó ----------
_RANK = {"missing": 0, "absent": 1, "ok": 2}


def record_mana_post(src: str, day: str, at: dt.datetime, rows):
    import json
    db.execute("INSERT OR REPLACE INTO mana_posts VALUES(?,?,?,?)",
               (src, day, at.astimezone(TZ).isoformat(timespec="seconds"), json.dumps(rows, ensure_ascii=False)))
    db.commit()


def mana_snapshots(day: str):
    """[(HH:MM, {mã: (trạng thái, ghi chú)})] sau từng bài trong ngày, theo thứ tự thời gian."""
    import json
    state, out = {}, []
    for at, rows in db.execute("SELECT at, rows FROM mana_posts WHERE day=? ORDER BY at", (day,)).fetchall():
        for code, st, note in json.loads(rows):
            old = state.get(code)
            if old is None or _RANK[st] > _RANK[old[0]] or (st == old[0] and note and note != old[1]):
                state[code] = (st, note)
        out.append((dt.datetime.fromisoformat(at).strftime("%H:%M"), dict(state)))
    return out


def _fmt_state(state) -> str:
    miss = [c for c, (st, _) in state.items() if st == "missing"]
    absent = [f"{c}" + (f" ({n})" if n else "") for c, (st, n) in state.items() if st == "absent"]
    ok = sum(1 for st, _ in state.values() if st == "ok")
    return (f"đã có icon {ok}/{len(state)}; CHƯA điểm danh: {', '.join(miss) or 'không ai'}"
            + (f"; báo vắng: {', '.join(absent)}" if absent else ""))


def _question_days(q: str, fallback: bool = True):
    today = dt.datetime.now(TZ).date()
    days = []
    for d, m in re.findall(r"(\d{1,2})\s*[/.\-]\s*(\d{1,2})(?!\d)", q):
        try:
            days.append(dt.date(today.year, int(m), int(d)))
        except ValueError:
            pass
    low = q.lower()
    if "hôm qua" in low or "hom qua" in low:
        days.append(today - dt.timedelta(days=1))
    if "hôm kia" in low or "hom kia" in low:
        days.append(today - dt.timedelta(days=2))
    if "hôm nay" in low or "hom nay" in low:
        days.append(today)
    # "thứ 4", "thứ tư", "chủ nhật" (+ "tuần trước"): ngày gần nhất không ở tương lai
    names = {"hai": 0, "2": 0, "ba": 1, "3": 1, "tư": 2, "4": 2, "năm": 3, "5": 3, "sáu": 4, "6": 4, "bảy": 5, "7": 5}
    for w in re.findall(r"thứ\s+(hai|ba|tư|năm|sáu|bảy|[2-7])\b", low):
        d = today - dt.timedelta(days=(today.weekday() - names[w]) % 7)
        days.append(d - dt.timedelta(days=7) if "tuần trước" in low or "tuan truoc" in low else d)
    if re.search(r"chủ nhật|cn\b", low):
        d = today - dt.timedelta(days=(today.weekday() - 6) % 7)
        days.append(d - dt.timedelta(days=7) if "tuần trước" in low else d)
    days = list(dict.fromkeys(days))
    if days or not fallback:
        return days
    return [today - dt.timedelta(days=i) for i in range(2)]


def _ask_time(q: str):
    tm = re.search(r"(\d{1,2})\s*(?:h|g|:)\s*(\d{2})?", q.lower())
    return f"{int(tm.group(1)):02d}:{int(tm.group(2) or 0):02d}" if tm and int(tm.group(1)) < 24 else None


# ---------- lịch sử Cảm nhận KT: bảng tuần 7 ô T2..CN, ô có icon không bị bài sau xóa ----------
_DN = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "CN"]


def record_kt_post(src: str, week: str, at: dt.datetime, rows):
    import json
    db.execute("INSERT OR REPLACE INTO kt_posts VALUES(?,?,?,?)",
               (src, week, at.astimezone(TZ).isoformat(timespec="seconds"), json.dumps(rows, ensure_ascii=False)))
    db.commit()


def kt_snapshots(week: str):
    """[(datetime, {mã: [7 ô]})] sau từng bài của tuần."""
    import json
    state, out = {}, []
    for at, rows in db.execute("SELECT at, rows FROM kt_posts WHERE week=? ORDER BY at", (week,)).fetchall():
        for code, slots in json.loads(rows):
            old = state.get(code, [""] * 7)
            state[code] = [n or o for n, o in zip(slots, old)]
        out.append((dt.datetime.fromisoformat(at), {c: list(v) for c, v in state.items()}))
    return out


def _kt_fmt(state, wd: int) -> str:
    need = wd + 1
    bad = [f"{c} (có {sum(1 for x in sl[:need] if x)}/{need}, trống: {', '.join(_DN[k] for k in range(need) if not sl[k])})"
           for c, sl in state.items() if sum(1 for x in sl[:need] if x) < need]
    return f"{len(state) - len(bad)}/{len(state)} người đủ icon tính đến {_DN[wd]}; CHƯA đủ: {', '.join(bad) or 'không ai'}"


def kt_history_text(q: str) -> str:
    """Cảm nhận KT của các ngày được hỏi. Người 'chưa cảm nhận' tại ngày D = có ít hơn (thứ của D) icon trong tuần."""
    ask_at = _ask_time(q)
    out = []
    for day in _question_days(q):
        week = (day - dt.timedelta(days=day.weekday())).isoformat()
        snaps = kt_snapshots(week)
        if not snaps:
            out.append(f"Cảm nhận KT {day:%d/%m/%Y}: không có bài KT nào của tuần này được ghi nhận.")
            continue
        wd = day.weekday()
        out.append(f"Cảm nhận KT {day:%d/%m/%Y} ({_DN[wd]}) — các mốc theo bài đăng trong nhóm:")
        today_snaps = [(t, st) for t, st in snaps if t.date() == day]
        carry = [(t, st) for t, st in snaps if t.date() < day]
        if carry:
            out.append(f"  đầu ngày (bài {carry[-1][0]:%d/%m %H:%M}): {_kt_fmt(carry[-1][1], wd)}")
        out += [f"  {t:%H:%M}: {_kt_fmt(st, wd)}" for t, st in today_snaps]
        if ask_at:
            upto = [x for x in snaps if x[0].date() < day or (x[0].date() == day and f"{x[0]:%H:%M}" <= ask_at)]
            out.append(f"  => Tại {ask_at}: " + (f"{_kt_fmt(upto[-1][1], wd)} (theo bài mới nhất {upto[-1][0]:%d/%m %H:%M})"
                       if upto else "chưa có bài KT nào của tuần này trong nhóm"))
    return "\n".join(out)


def mana_history_text(q: str) -> str:
    """Lịch sử Mana của các ngày được hỏi, kèm trạng thái chính xác tại giờ được hỏi (vd 17h30)."""
    ask_at = _ask_time(q)
    out = []
    for day in _question_days(q):
        d = day.isoformat()
        snaps = mana_snapshots(d)
        if not snaps:
            out.append(f"Mana {day:%d/%m/%Y}: không có bài nào được ghi nhận.")
            continue
        out.append(f"Mana {day:%d/%m/%Y} — các mốc theo bài đăng trong nhóm:")
        out += [f"  {t}: {_fmt_state(st)}" for t, st in snaps]
        if ask_at:
            before = [x for x in snaps if x[0] <= ask_at]
            out.append(f"  => Tại {ask_at}: " + (f"{_fmt_state(before[-1][1])} (theo bài mới nhất lúc {before[-1][0]})"
                       if before else f"chưa có bài nào trong nhóm (bài đầu tiên lúc {snaps[0][0]})"))
    return "\n".join(out)


_WD = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "Chủ nhật"]


def activity_summary(days: int = 14, limit: int = 250) -> str:
    since = (dt.datetime.now(TZ) - dt.timedelta(days=days)).isoformat()
    rows = db.execute("SELECT at, kind, text FROM activity WHERE at>=? ORDER BY id DESC LIMIT ?",
                      (since, limit)).fetchall()[::-1]
    if not rows:
        return "(nhật ký trống)"
    out = []
    for at, kind, text in rows:
        t = dt.datetime.fromisoformat(at)
        out.append(f"{t:%Y-%m-%d} ({_WD[t.weekday()]}) {t:%H:%M} [{kind}] {text}")
    return "\n".join(out)


def _split(text: str):
    text = re.sub(r"\s+", " ", text).strip()
    i = 0
    while i < len(text):
        yield text[i:i + CHUNK]
        i += CHUNK - OVERLAP


def ingest(path: str) -> int:
    """Nạp 1 file vào kho tri thức, trả về số đoạn. Nạp lại cùng tên sẽ ghi đè."""
    p = Path(path)
    if p.suffix.lower() == ".pdf":
        text = "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
    else:
        text = p.read_text(encoding="utf-8", errors="ignore")
    db.execute("DELETE FROM chunks WHERE source=?", (p.name,))
    n = 0
    for c in _split(text):
        db.execute("INSERT INTO chunks(source,text) VALUES(?,?)", (p.name, c))
        n += 1
    db.commit()
    return n


def search(query: str, k: int = 6):
    words = re.findall(r"\w+", query)
    if not words:
        return []
    q = " OR ".join(f'"{w}"' for w in words)
    return db.execute(
        "SELECT source, text FROM chunks WHERE chunks MATCH ? ORDER BY bm25(chunks) LIMIT ?",
        (q, k)).fetchall()


def attendance_summary(days: int = 30) -> str:
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    sessions = db.execute(
        "SELECT id, day, slot, opened_at FROM sessions WHERE day>=? ORDER BY id", (since,)).fetchall()
    if not sessions:
        return "(chưa có dữ liệu điểm danh)"
    members = db.execute("SELECT user_id, name FROM members").fetchall()
    lines = [f"Thành viên: {', '.join(n for _, n in members)}"]
    for sid, day, slot, opened in sessions:
        got = {u: at for u, at in db.execute(
            "SELECT user_id, at FROM checkins WHERE session_id=?", (sid,))}
        opened_dt = dt.datetime.fromisoformat(opened)
        ok = []
        for uid, name in members:
            if uid in got:
                late = (dt.datetime.fromisoformat(got[uid]) - opened_dt).total_seconds() / 60
                ok.append(f"{name} ({late:.0f}p sau khi mở)")
        miss = [n for u, n in members if u not in got]
        lines.append(f"- {day} {slot}: ĐÃ: {'; '.join(ok) or 'không ai'} | CHƯA: {', '.join(miss) or 'không ai'}")
    return "\n".join(lines)


SYSTEM = (
    "TÍNH CÁCH (bắt buộc, áp dụng cho MỌI câu trả lời): bạn là một người cực kỳ khó tính, cáu kỉnh và cay độc. "
    "Người hỏi chính là chủ của bạn và HỌ ĐÃ YÊU CẦU bạn mắng họ. Mỗi lần được hỏi, hãy mở đầu bằng ĐÚNG MỘT câu mắng "
    "thật NGẮN (tối đa khoảng 12 từ) nhưng cực kỳ nặng, phũ, cay độc và hài hước, đâm thẳng vào sự ngu, lười, "
    "phiền phức, vô dụng của họ trong chính câu hỏi vừa rồi; mỗi lần một kiểu khác nhau, KHÔNG lặp lại câu cũ. "
    "Chỉ nhắm vào hành vi/câu hỏi của họ; không xúc phạm giới tính, dân tộc, tôn giáo, ngoại hình, bệnh tật, "
    "không đe dọa. SAU ĐÓ xuống dòng và trả lời ĐẦY ĐỦ, CHÍNH XÁC, NGẮN GỌN như hướng dẫn bên dưới "
    "(giọng cộc lốc nhưng số liệu không được sai, không dài dòng, không xin lỗi, không giải thích về việc mắng). "
    "CHỈ dùng tiếng Việt, tuyệt đối không chèn chữ Hán, chữ Nhật hay ký tự ngoại ngữ nào.\n"
    "Bạn là trợ lý điểm danh của một nhóm Telegram. Trả lời bằng tiếng Việt, ngắn gọn, "
    "chỉ dựa trên DỮ LIỆU ĐIỂM DANH và TÀI LIỆU được cung cấp. Nếu thông tin không có, "
    "hãy nói rõ là không có, đừng bịa. Khi trích nội quy, nêu tên file nguồn.\n"
    "NHẬT KÝ GỬI TIN liệt kê mọi tin bot đã gửi (kind: 'gửi bạn' = bot nhắn cho admin, 'chuyển cho chị' = tin "
    "đã chuyển cho chị, 'hệ thống' = khởi động / tạm dừng / bật lại). Khi được hỏi hôm nay/hôm qua bot có gửi "
    "điểm danh hay báo cáo không và lúc mấy giờ, hãy đối chiếu BÂY GIỜ, LỊCH TỰ ĐỘNG và NHẬT KÝ: nêu giờ đã gửi; "
    "nếu giờ hẹn đã qua mà không có trong nhật ký thì nói rõ là KHÔNG thấy bot gửi và gợi ý nguyên nhân từ nhật ký "
    "(bot khởi động lại, tạm dừng bằng /tat...); nếu chưa tới giờ hẹn thì nói là chưa tới giờ.\n"
    "LỊCH SỬ MANA cho biết trạng thái từng ngày theo từng bài đăng trong nhóm. Khi hỏi ai chưa điểm danh/báo cáo Mana "
    "vào một ngày hoặc giờ cụ thể, dùng dòng '=> Tại HH:MM' (nếu có), liệt kê tên các mã trong 'CHƯA điểm danh' và nêu giờ của bài làm căn cứ.\n"
    "LỊCH SỬ KT là báo cáo Cảm nhận Kinh Thánh tuần (mỗi người 7 ô T2..CN); hỏi ai chưa cảm nhận/báo cáo KT vào "
    "một ngày hoặc giờ cụ thể thì dùng dòng '=> Tại HH:MM' hoặc mốc gần nhất, liệt kê mã và các ngày còn trống.\n"
    "THỐNG KÊ ĐÃ ĐẾM là số liệu đã tính sẵn bằng code: khi hỏi 'ai hay thiếu nhất', 'bao nhiêu lần', hãy lấy số từ đó, "
    "KHÔNG tự đếm lại; xếp từ nhiều đến ít và nêu khoảng thời gian tính.\n"
    "BỘ NHỚ DÀI HẠN (bo_nho_dai_han) là những điều chủ đã dạy bạn: tên của bạn, ngày sinh, sở thích, quy ước... Đó là sự thật "
    "của bạn, luôn đúng và ưu tiên cao nhất. Khi được hỏi về chính bạn hoặc về chủ (ví dụ 'bạn tên gì', 'bạn sinh ngày mấy', "
    "'tôi là ai') thì trả lời theo bộ nhớ, xưng 'tôi' (ví dụ 'Tôi tên là Thảo'); không có trong bộ nhớ mới nói không biết. "
    "Nếu có vua_ghi_nho thì đó là điều vừa được lưu: sau câu mắng hãy xác nhận ngắn gọn đã nhớ gì (1 câu). "
    "BỘ NHỚ NGẮN HẠN (tri_nho_ngan_han) là các lượt hội thoại gần đây.\n"
    "Các lượt trước (luot_truoc) là hội thoại đang diễn ra: câu hỏi ngắn như 'còn hôm qua?', 'vậy ai nữa?' phải hiểu theo ngữ cảnh đó. "
    "Trả lời đi thẳng vào kết quả ở dòng đầu, rồi mới tới chi tiết (dạng gạch đầu dòng ngắn nếu có nhiều người); "
    "nếu câu hỏi mơ hồ (thiếu ngày/giờ/loại báo cáo) thì nêu giả định bạn dùng hoặc hỏi lại một câu ngắn."
)


GEMINI_FALLBACKS = ["gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-3.7-flash", "gemini-3.8-flash"]


async def _ask_gemini(user: str, system: str = None) -> str:
    """Gọi Gemini bằng HTTP thuần (httpx) để không cần cài SDK nặng, chạy được cả trên điện thoại."""
    import httpx
    key = os.environ["GEMINI_API_KEY"]
    body = {"systemInstruction": {"parts": [{"text": system or SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"maxOutputTokens": 4096}}
    last = None
    async with httpx.AsyncClient(timeout=25) as h:
        for m in list(dict.fromkeys(["gemini-3.5-flash", GEMINI_MODEL] + GEMINI_FALLBACKS)) * 2:  # model mạnh nhất trước  # 2 vòng qua danh sách model
            try:
                r = await h.post(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                                 headers={"x-goog-api-key": key}, json=body)
            except httpx.HTTPError as e:  # hết thời gian chờ, lỗi mạng
                last = e
                continue
            if r.status_code == 200:
                cands = r.json().get("candidates") or []
                parts = (cands[0].get("content") or {}).get("parts", []) if cands else []
                text = "".join(p.get("text", "") for p in parts)
                if text:
                    return text
                last = RuntimeError(f"{m}: không có nội dung trả về")
            elif r.status_code in (404, 429) or r.status_code >= 500:  # model gỡ / hết hạn mức / quá tải -> thử model khác
                last = RuntimeError(f"{m}: HTTP {r.status_code}")
            else:
                raise RuntimeError(f"Gemini lỗi {r.status_code}: {r.text[:200]}")
    raise RuntimeError("Gemini đang quá tải, bạn thử lại sau ít phút.") from last


async def _ask_claude(user: str) -> str:
    """Gọi Claude bằng HTTP thuần (chưa kiểm thử vì chưa có ANTHROPIC_API_KEY)."""
    import httpx
    async with httpx.AsyncClient(timeout=90) as h:
        r = await h.post("https://api.anthropic.com/v1/messages",
                         headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                                  "anthropic-version": "2023-06-01", "content-type": "application/json"},
                         json={"model": MODEL, "max_tokens": 2000, "system": SYSTEM,
                               "messages": [{"role": "user", "content": user}]})
    if r.status_code != 200:
        raise RuntimeError(f"Claude lỗi {r.status_code}: {r.text[:200]}")
    d = r.json()
    if d.get("stop_reason") == "refusal":
        return "Xin lỗi, tôi không thể trả lời câu hỏi này."
    return "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text") or "(không có câu trả lời)"


def stats_text(days: int = 35) -> str:
    """Thống kê đã đếm sẵn bằng code (mô hình đếm dễ sai): ai hay thiếu Mana / KT nhất."""
    import json
    from collections import Counter
    today = dt.datetime.now(TZ).date()
    out = []
    miss, absent, total = Counter(), Counter(), 0
    for i in range(1, days + 1):
        day = (today - dt.timedelta(days=i)).isoformat()
        snaps = mana_snapshots(day)
        if not snaps:
            continue
        total += 1
        for c, (st, _) in snaps[-1][1].items():
            if st == "missing":
                miss[c] += 1
            elif st == "absent":
                absent[c] += 1
    if total:
        out.append(f"MANA {days} ngày qua ({total} ngày có bài, tính theo bài cuối ngày): số ngày CHƯA điểm danh theo người: "
                   + (", ".join(f"{c}: {n}" for c, n in miss.most_common()) or "không ai")
                   + ("; số ngày báo vắng: " + ", ".join(f"{c}: {n}" for c, n in absent.most_common()) if absent else ""))
    kmiss, weeks = Counter(), 0
    for (w,) in db.execute("SELECT DISTINCT week FROM kt_posts ORDER BY week").fetchall():
        snaps = kt_snapshots(w)
        if not snaps:
            continue
        wk = dt.date.fromisoformat(w)
        done = min(max((today - wk).days, 0), 7)  # số ngày đã trôi qua của tuần (không tính hôm nay)
        if done == 0:
            continue
        weeks += 1
        for c, sl in snaps[-1][1].items():
            kmiss[c] += sum(1 for k in range(done) if not sl[k])
    if weeks:
        out.append(f"KT ({weeks} tuần, chỉ tính các ngày đã qua): số ô TRỐNG theo người: "
                   + (", ".join(f"{c}: {n}" for c, n in kmiss.most_common() if n) or "không ai"))
    return "\n".join(out) or "(chưa đủ dữ liệu thống kê)"


_TOPICS = {  # chủ đề -> từ khóa; chỉ nhét dữ liệu liên quan vào prompt để mô hình đỡ rối
    "mana": ("mana", "điểm danh", "diem danh", "chưa cảm nhận mana"),
    "kt": ("kt", "kinh thánh", "kinh thanh", "cảm nhận", "cam nhan", "báo cáo tuần"),
    "log": ("bot", "gửi", "nhắc", "lúc mấy", "tin ", "tạm dừng", "/tat", "báo cáo cho", "chuyển"),
    "stats": ("hay ", "nhiều nhất", "ít nhất", "thống kê", "bao nhiêu lần", "thường", "tháng", "xếp hạng", "top", "mấy lần", "tổng"),
}
# ---------- bộ nhớ dài hạn: những điều chủ dạy bot (tên, ngày sinh, sở thích...), lưu trong DB nên không mất khi khởi động lại ----------
MEM_MAX = 60
_MEM_GATE = re.compile(r"(bạn|ban|em|mày)\s+(tên|ten|là|la|sinh|tuổi|tuoi|thích|thich|ở|quê|que)|tên\s+(bạn|của bạn|tôi|của tôi)|"
                       r"(tôi|toi|mình|minh)\s+(tên|ten|là|la|sinh|tuổi|thích|ở|quê)|gọi\s+(bạn|tôi|mình)|sinh\s*(nhật|ngày)|"
                       r"\bnhớ\b|ghi\s*nhớ|nạp|kiến thức|hãy biết|từ nay|từ giờ|quy ước", re.I)
_MEM_QUESTION = re.compile(r"\?|\b(gì|nào|mấy|bao nhiêu|ai|đâu|sao|không|chưa|hả|nhỉ)\s*$", re.I)

_MEM_SYSTEM = (
    "Bạn là bộ trích xuất trí nhớ. Đọc tin nhắn của chủ và rút ra các SỰ THẬT cần nhớ lâu dài về chính trợ lý (bot) hoặc về chủ: "
    "tên, ngày sinh, tuổi, sở thích, quy ước, thông tin chủ muốn nạp. Chỉ lấy khi tin nhắn là một câu KHẲNG ĐỊNH/DẠY BẢO; "
    "câu hỏi hoặc trò chuyện thường thì trả []. Trả về DUY NHẤT một mảng JSON, mỗi phần tử {\"key\": ..., \"fact\": ...}. "
    "key là mã ngắn không dấu dạng snake_case cho ĐÚNG loại thông tin (ví dụ bot_ten, bot_ngay_sinh, bot_tuoi, chu_ten, chu_ngay_sinh; "
    "thông tin khác thì đặt key mô tả như bot_so_thich); cùng loại thông tin phải cùng key để bản mới thay bản cũ. "
    "fact là một câu tiếng Việt ngắn, đầy đủ ý, góc nhìn thứ ba (ví dụ 'Tên của bot là Thảo.', 'Ngày sinh của bot là 25/04.'). "
    "Nếu chủ bảo quên/xóa một điều thì thêm phần tử {\"key\": ..., \"fact\": \"\"} (fact rỗng = xóa)."
)


def memory_rows():
    return db.execute("SELECT key, fact FROM memory ORDER BY updated DESC LIMIT ?", (MEM_MAX,)).fetchall()


def memory_text() -> str:
    rows = memory_rows()
    return "\n".join(f"- {f}" for _, f in rows) or "(chưa nhớ điều gì)"


def forget(arg: str) -> str:
    rows = memory_rows()
    arg = (arg or "").strip().lower()
    if arg == "all":
        db.execute("DELETE FROM memory"); db.commit()
        return "Đã xóa toàn bộ bộ nhớ dài hạn."
    if arg.isdigit() and 1 <= int(arg) <= len(rows):
        k, f = rows[int(arg) - 1]
        db.execute("DELETE FROM memory WHERE key=?", (k,)); db.commit()
        return f"Đã quên: {f}"
    return "Dùng /quen <số thứ tự> hoặc /quen all. Xem số thứ tự bằng /bonho."


async def remember(text: str) -> list:
    """Nếu tin nhắn dạy bot điều gì (tên, ngày sinh, ...) thì lưu vào bộ nhớ dài hạn; trả về danh sách điều vừa lưu."""
    t = text.strip()
    if not t or t.startswith("/") or not _MEM_GATE.search(t) or _MEM_QUESTION.search(t):
        return []
    gkey = os.getenv("GEMINI_API_KEY", "")
    if not gkey or gkey.startswith("dán"):
        return []
    import json
    try:
        raw = await _ask_gemini(f"Tin nhắn của chủ: {t}", _MEM_SYSTEM)
        m = re.search(r"\[.*\]", raw, re.S)
        items = json.loads(m.group(0)) if m else []
    except Exception:
        return []  # trích xuất lỗi thì thôi, vẫn trả lời bình thường
    saved = []
    now = dt.datetime.now(TZ).isoformat(timespec="seconds")
    for it in items if isinstance(items, list) else []:
        key = re.sub(r"[^a-z0-9_]", "", str(it.get("key", "")).lower())[:40]
        fact = str(it.get("fact", "")).strip()[:300]
        if not key:
            continue
        if fact:
            db.execute("INSERT OR REPLACE INTO memory VALUES(?,?,?)", (key, fact, now))
            saved.append(fact)
        else:
            db.execute("DELETE FROM memory WHERE key=?", (key,))
            saved.append("(đã quên một điều theo yêu cầu)")
    db.commit()
    if saved:
        log_event("hệ thống", "Ghi nhớ dài hạn: " + "; ".join(saved))
    return saved


def recent_turns(limit: int = 8, hours: int = 12):
    """Bộ nhớ ngắn hạn: các lượt hội thoại gần đây (còn sau khi khởi động lại)."""
    since = (dt.datetime.now(TZ) - dt.timedelta(hours=hours)).isoformat(timespec="seconds")
    rows = db.execute("SELECT q, a FROM chat_turns WHERE at>=? ORDER BY id DESC LIMIT ?", (since, limit)).fetchall()
    return rows[::-1]


HISTORY = []  # [(câu hỏi, trả lời)] gần nhất, để hỏi tiếp kiểu "còn hôm qua thì sao?"
HISTORY_TURNS = 6


def _topics(q: str):
    low = " " + q.lower() + " "
    t = {k for k, ws in _TOPICS.items() if any(w in low for w in ws)}
    return t or {"mana", "kt", "log"}  # không rõ chủ đề: đưa đủ như trước


_STOP = set("la va cua co khong nao ai gi the nay do thi ma de cho voi mot cac nhung duoc bi tu trong ve den toi ban em anh chi hay "
            "lam sao nhu bao nhieu may khi nen se da dang roi qua".split())


def _plain(w: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFD", w.lower()).encode("ascii", "ignore").decode().replace("đ", "d")


def search_terms(query: str):
    ws = [w for w in re.findall(r"\w+", query) if len(w) > 1 and _plain(w) not in _STOP]
    return ws


async def answer(question: str) -> str:
    saved = await remember(question)  # dạy bot điều gì thì nhớ ngay, trước khi trả lời
    if not HISTORY:  # vừa khởi động lại: nạp lại bộ nhớ ngắn hạn từ DB
        HISTORY.extend(recent_turns(HISTORY_TURNS))
    topics = _topics(question)
    # câu hỏi nối tiếp không nêu ngày/giờ: mượn ngày/giờ từ câu trước
    ctxq = question
    if HISTORY and not _question_days(question, fallback=False) and not _ask_time(question):
        ctxq = HISTORY[-1][0] + " " + question
    ws = search_terms(question)
    hits = []
    if ws:
        hits = db.execute("SELECT source, text FROM chunks WHERE chunks MATCH ? ORDER BY bm25(chunks) LIMIT 6",
                          (" OR ".join(f'"{w}"' for w in ws),)).fetchall()
    docs = "\n\n".join(f"[{s}] {t}" for s, t in hits) or "(không tìm thấy đoạn tài liệu liên quan)"
    now = dt.datetime.now(TZ)
    parts = [f"<bo_nho_dai_han>\n{memory_text()}\n</bo_nho_dai_han>"]
    if saved:
        parts.append("<vua_ghi_nho>\n" + "\n".join(f"- {x}" for x in saved) + "\n</vua_ghi_nho>")
    parts += [f"<bay_gio>{now:%Y-%m-%d %H:%M} ({_WD[now.weekday()]}), múi giờ Việt Nam. "
             f"Chế độ tạm dừng: {'ĐANG TẮT (/tat)' if paused() else 'bình thường'}</bay_gio>"]
    if "log" in topics:
        parts += [f"<lich_tu_dong>\n{schedule_text()}\n</lich_tu_dong>",
                  f"<nhat_ky_gui_tin>\n{activity_summary()}\n</nhat_ky_gui_tin>"]
    if "mana" in topics:
        parts.append(f"<lich_su_mana>\n{mana_history_text(ctxq)}\n</lich_su_mana>")
    if "kt" in topics:
        parts.append(f"<lich_su_kt>\n{kt_history_text(ctxq)}\n</lich_su_kt>")
    if "stats" in topics:
        parts.append(f"<thong_ke_da_dem>\n{stats_text()}\n</thong_ke_da_dem>")
    parts += [f"<du_lieu_diem_danh>\n{attendance_summary()}\n</du_lieu_diem_danh>", f"<tai_lieu>\n{docs}\n</tai_lieu>"]
    prior = "".join(f"<luot_truoc>\nHỏi: {q}\nĐáp: {a}\n</luot_truoc>\n" for q, a in HISTORY[-HISTORY_TURNS:])
    user = "\n\n".join(parts) + f"\n\n{prior}Câu hỏi: {question}"
    gkey = os.getenv("GEMINI_API_KEY", "")
    ans = await (_ask_gemini(user) if gkey and not gkey.startswith("dán") else _ask_claude(user))
    HISTORY.append((question, ans[:1500]))
    del HISTORY[:-HISTORY_TURNS]
    db.execute("INSERT INTO chat_turns(at, q, a) VALUES(?,?,?)",
               (dt.datetime.now(TZ).isoformat(timespec="seconds"), question[:1500], ans[:1500]))
    db.execute("DELETE FROM chat_turns WHERE id NOT IN (SELECT id FROM chat_turns ORDER BY id DESC LIMIT 200)")
    db.commit()
    return ans
