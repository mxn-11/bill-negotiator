#!/usr/bin/env python3
"""Bill negotiator agent. Runs on a Fly.io Sprite.
Memory: local disk (persistent) + Pinecone via Sprites connector gateway.
No provider key ever enters the Sprite."""
import json, os, re, sqlite3, urllib.request, urllib.error, hashlib, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

def _discover_gateway():
    """Find the Pinecone connector gateway inside the Sprite. The credential
    lives in the gateway, never in this code or the Sprite."""
    env = os.environ.get("PINECONE_GATEWAY")
    if env:
        return env
    try:
        req = urllib.request.Request("http://sprite.internal/v1/gateway/list")
        with urllib.request.urlopen(req, timeout=10) as r:
            for conn in json.loads(r.read() or b"{}").get("connections", []):
                if conn.get("provider") == "pinecone":
                    return "http://sprite.internal/v1/gateway/pinecone/" + conn["id"]
    except Exception:
        pass
    return ""

GW = _discover_gateway()
INDEX = "bill-memory"
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db")

def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS bills(
      id INTEGER PRIMARY KEY, provider TEXT, month TEXT, amount REAL,
      currency TEXT DEFAULT 'IDR', note TEXT, created TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS providers(
      provider TEXT PRIMARY KEY, due_day INTEGER, competitor TEXT,
      competitor_price REAL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS negotiations(
      id INTEGER PRIMARY KEY, provider TEXT, argument TEXT, outcome TEXT,
      saved REAL DEFAULT 0, created TEXT)""")
    return c

def gw(path, payload=None, method=None):
    if not GW:
        return 0, {"error": "no connector gateway discovered"}
    req = urllib.request.Request(GW + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method or ("POST" if payload is not None else "GET"))
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Pinecone-API-Version", "2025-10")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode(errors="replace")[:400]}
    except Exception as e:
        return 0, {"error": str(e)}

def embed(text):
    s, b = gw("/embed", {"model": "multilingual-e5-large",
                          "parameters": {"input_type": "passage", "truncate": "END"},
                          "inputs": [{"text": text}]})
    try: return b["data"][0]["values"]
    except Exception: return None

def remember(text, meta):
    v = embed(text)
    if not v: return False
    vid = hashlib.sha256(text.encode()).hexdigest()[:24]
    s, b = gw(f"/indexes/{INDEX}/vectors/upsert",
              {"vectors": [{"id": vid, "values": v, "metadata": {**meta, "text": text[:500]}}]})
    return s in (200, 201)

def recall(text, k=3):
    v = embed(text)
    if not v: return []
    s, b = gw(f"/indexes/{INDEX}/query",
              {"vector": v, "topK": k, "includeMetadata": True})
    return [m.get("metadata", {}) for m in b.get("matches", [])]

def memory_status(c):
    bills = c.execute("SELECT COUNT(*) FROM bills").fetchone()[0]
    negs = c.execute("SELECT COUNT(*) FROM negotiations").fetchone()[0]
    # probe the connector gateway: list indexes through it, no key in the Sprite
    code, body = gw("/indexes")
    connected = code == 200
    index_names = [i.get("name") for i in body.get("indexes", [])] if connected else []
    return {"connector": "pinecone", "via": "Sprites gateway",
            "connected": connected, "index": INDEX,
            "index_present": INDEX in index_names,
            "local_records": bills + negs, "bills": bills, "negotiations": negs,
            "key_in_sprite": False,
            "mode": "full" if connected else "local-only (connector unreachable, agent keeps working from disk)"}

def _safe_recall(provider):
    try:
        return recall(provider + " bill negotiation")
    except Exception:
        return []


MONTHS = {m: i + 1 for i, m in enumerate(
    ["january","february","march","april","may","june","july","august",
     "september","october","november","december"])}
MONTHS.update({m: i + 1 for i, m in enumerate(
    ["januari","februari","maret","april","mei","juni","juli","agustus",
     "september","oktober","november","desember"])})
PROVIDERS = ["indihome","telkom","pln","netflix","spotify","youtube","disney",
             "hbo","gym","internet","wifi","listrik","air","pdam","bpjs",
             "telkomsel","indosat","xl","tri","smartfren","first media",
             "myrepublic","biznet","iconnet","starlink","apple","google",
             "microsoft","amazon","hulu","paramount","vidio","viu","iqiyi"]

def parse_bill_text(text):
    """Read provider, month and amount out of a pasted bill email or receipt."""
    low = text.lower()
    provider = next((p.title() for p in PROVIDERS if p in low), None)
    if not provider:
        m = re.search(r"(?:from|dari|provider|tagihan)\s*[:\-]?\s*([A-Za-z][A-Za-z0-9 .&]{1,30})", text)
        provider = m.group(1).strip().title() if m else "Unknown"
    month = None
    m = re.search(r"(20\d\d)[-/](0?[1-9]|1[0-2])\b", text)
    if m:
        month = f"{m.group(1)}-{int(m.group(2)):02d}"
    else:
        for name, num in MONTHS.items():
            m = re.search(name + r"\s+(20\d\d)", low)
            if m:
                month = f"{m.group(1)}-{num:02d}"; break
    if not month:
        now = datetime.datetime.now(datetime.timezone.utc)
        month = now.strftime("%Y-%m")
    amounts = []
    for raw in re.findall(r"(?:rp|idr|\$|usd)?\s*([0-9][0-9.,]{2,})", low):
        cleaned = raw.replace(".", "").replace(",", ".")
        try:
            val = float(cleaned)
        except ValueError:
            continue
        if 1000 <= val <= 100_000_000:
            amounts.append(val)
    amount = max(amounts) if amounts else None
    return {"provider": provider, "month": month, "amount": amount,
            "confidence": "high" if provider != "Unknown" and amount else "check"}

def history(c, provider):
    rows = c.execute("SELECT * FROM bills WHERE provider=? ORDER BY month", (provider,)).fetchall()
    return [dict(r) for r in rows]

def analyze(c, provider):
    h = history(c, provider)
    if len(h) < 2: return {"provider": provider, "months": len(h), "verdict": "not enough history yet"}
    first, last, prev = h[0]["amount"], h[-1]["amount"], h[-2]["amount"]
    change = (last - prev) / prev * 100 if prev else 0
    total_change = (last - first) / first * 100 if first else 0
    negs = [dict(r) for r in c.execute(
        "SELECT * FROM negotiations WHERE provider=? ORDER BY id", (provider,)).fetchall()]
    failed = [n["argument"] for n in negs if n["outcome"] == "failed"]
    won = [n for n in negs if n["outcome"] == "won"]
    return {"provider": provider, "months": len(h), "first": first, "previous": prev,
            "latest": last, "change_pct": round(change, 1),
            "total_change_pct": round(total_change, 1),
            "failed_arguments": failed, "won_count": len(won),
            "total_saved": sum(n["saved"] for n in won)}

def review(c):
    providers = [r[0] for r in c.execute("SELECT DISTINCT provider FROM bills")]
    items, total_saved, alerts = [], 0, []
    for prov in providers:
        a = analyze(c, prov)
        if a.get("months", 0) < 2:
            items.append({**a, "status": "watching"}); continue
        total_saved += a["total_saved"]
        # forecast next month from average monthly growth
        h = history(c, prov)
        growth = (h[-1]["amount"] / h[0]["amount"]) ** (1 / max(len(h) - 1, 1)) - 1
        a["forecast_next"] = round(h[-1]["amount"] * (1 + growth))
        a["monthly_growth_pct"] = round(growth * 100, 1)
        # anomaly: latest jump far above typical jump
        jumps = [(h[i]["amount"] - h[i-1]["amount"]) / h[i-1]["amount"] * 100
                 for i in range(1, len(h))]
        typical = sorted(jumps)[len(jumps)//2] if jumps else 0
        a["anomaly"] = bool(jumps and jumps[-1] > max(typical * 2, 10))
        a["status"] = "negotiate now" if a["change_pct"] >= 10 or a["anomaly"] else                       "watch" if a["change_pct"] > 0 else "healthy"
        if a["status"] == "negotiate now":
            alerts.append(prov)
        items.append(a)
    today = datetime.datetime.now(datetime.timezone.utc).date()
    for it in items:
        row = c.execute("SELECT due_day, competitor, competitor_price FROM providers "
                        "WHERE provider=?", (it["provider"],)).fetchone()
        if row and row[0]:
            due = today.replace(day=min(row[0], 28))
            if due < today:
                due = (due + datetime.timedelta(days=32)).replace(day=min(row[0], 28))
            it["due_in_days"] = (due - today).days
            it["due_date"] = due.isoformat()
        if row and row[1]:
            it["competitor"] = row[1]; it["competitor_price"] = row[2]
    due_soon = [i["provider"] for i in items if i.get("due_in_days", 99) <= 7]
    items.sort(key=lambda x: -x.get("change_pct", 0))
    return {"providers": items, "alerts": alerts, "due_soon": due_soon,
            "total_saved": total_saved,
            "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}

def script(a, competitor=None, competitor_price=None):
    if a.get("months", 0) < 2:
        return "Record at least two months first. I negotiate from history, not from vibes."
    article = "an" if a["provider"][:1].lower() in "aeiou" else "a"
    direction = "up" if a["total_change_pct"] >= 0 else "down"
    last_dir = "up" if a["change_pct"] >= 0 else "down"
    lines = [
        f"Hello, I have been {article} {a['provider']} customer for {a['months']} months.",
        f"My bill went from {a['first']:,.0f} to {a['latest']:,.0f}, "
        f"{direction} {abs(a['total_change_pct'])}% since I started, "
        f"{last_dir} {abs(a['change_pct'])}% last month.",
        "I am not asking for a favour. I am asking to keep the price I signed up for, "
        "or I will move to a competitor this week.",
    ]
    if competitor and competitor_price:
        lines.insert(3, f"{competitor} offers me the same service for "
                        f"{competitor_price:,.0f}. Match it and I stay.")
    return "\n".join(lines)

def internal_notes(a):
    notes = []
    if a.get("failed_arguments"):
        notes.append("Do not reuse: " + "; ".join(a["failed_arguments"]))
    if a.get("won_count") and a.get("total_saved"):
        notes.append(f"Last win saved {a['total_saved']:,.0f}. Same approach.")
    return notes

PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Bill Negotiator — a personal agent on Fly.io Sprites</title><style>
*{box-sizing:border-box}
:root{--ink:#0b2540;--ink2:#334a63;--mute:#55657a;--line:#d6dfea;--paper:#ffffff;--page:#f4f7fb;--warn:#b42318;--save:#fde047;--bar:#c4d2e2;--soft:#eef3f8;--pine:#1f5a3a;--sred:#a62720}
body{font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Inter,sans-serif;margin:0;background:var(--page)!important;color:var(--ink);line-height:1.6;-webkit-font-smoothing:antialiased}
.wrap{max-width:820px;margin:0 auto;padding:48px 20px 72px;position:relative;z-index:1}
.topbar{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;row-gap:12px}
.eyebrow{font:600 11px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.16em;text-transform:uppercase;color:var(--ink2);margin:0}
.hero{margin:30px 0 26px}
h1{font-size:50px;line-height:1;letter-spacing:-.035em;margin:0 0 14px;font-weight:780;color:var(--ink)}
#memStatus{display:inline-flex;align-items:center;gap:8px;margin:0 0 18px;padding:6px 12px;border-radius:4px;background:var(--paper);border:1px solid var(--line);font:500 12.5px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink2);max-width:100%}
#memStatus::before{content:"";width:7px;height:7px;border-radius:1px;background:var(--ink);flex:none}
.lede{font-size:18px;color:var(--ink2);margin:0;max-width:620px;line-height:1.55}

/* Bill slip: a paper docket with punched tear-off holes on the left edge. */
.card{position:relative;background-color:var(--paper);background-image:radial-gradient(circle 5px at 0 11px,var(--page) 4.5px,transparent 5.5px);background-size:11px 22px;background-repeat:repeat-y;border:1px solid var(--line);border-left:0;border-radius:0 8px 8px 0;padding:26px 26px 26px 30px;margin:14px 0;
 box-shadow:0 1px 0 rgba(11,37,64,.05)}
.card::before{content:"";position:absolute;left:14px;top:12px;bottom:12px;border-left:2px dashed var(--line)}
.card h3{margin:0 0 4px;font-size:17px;font-weight:700;letter-spacing:-.005em;color:var(--ink)}
.card p{margin:0 0 16px;color:var(--mute);font-size:14px}
#reviewCard{padding-top:28px;padding-left:32px}
#reviewOut>div{border-top:1px dashed var(--line)!important;padding:14px 0!important;margin:0!important;align-items:baseline!important}
#reviewOut>div:first-child{border-top:0!important;padding-top:4px!important}
#reviewOut b{font-weight:700;font-size:16px;color:var(--ink)}
#reviewOut div[style*="text-align:right"] b{font:700 26px/1.1 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:-.03em;font-variant-numeric:tabular-nums}
#reviewOut b.up{color:var(--warn)}
#reviewOut div[style*="text-align:right"] span{display:block;margin-top:3px;color:var(--mute)!important;font:500 12px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace}
/* Status stamp: only real warnings get ink and a frame. */
#reviewOut span[style*="b3261e"]{display:inline-block;margin-left:6px;padding:1px 7px 0;border:1.5px solid var(--warn);border-radius:3px;color:var(--warn)!important;background:var(--paper);font:700 10.5px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.08em;text-transform:uppercase;transform:rotate(-2deg);vertical-align:1px}
#reviewOut>p{margin:14px 0 0!important;padding-top:14px;border-top:1px dashed var(--line);color:var(--ink2)!important;font-size:14px}
#reviewOut>p b:last-of-type{background:var(--save);color:var(--ink);padding:1px 7px;border-radius:3px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-variant-numeric:tabular-nums}

.row{display:flex;gap:10px;flex-wrap:wrap}
select,input{min-height:46px;padding:12px 14px;border-radius:6px;border:1px solid #b9c8d9;background:var(--paper);color:var(--ink);font-size:15px}
select{min-width:120px}
input{flex:1;min-width:150px}
textarea{font-family:inherit;border:1px solid #b9c8d9!important;border-radius:6px!important;padding:12px 14px!important;min-height:96px}
input:focus,select:focus,textarea:focus{outline:2px solid var(--ink);outline-offset:2px;border-color:transparent}
button{padding:12px 20px;min-height:46px;border-radius:6px;border:0;background:var(--ink);color:#fff;font-weight:650;cursor:pointer;font-size:15px;transition:filter .15s,transform .06s}
button:hover{filter:brightness(1.15)}button:active{transform:translateY(1px)}
button:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
button:disabled{opacity:.4;cursor:not-allowed;transform:none}
#santaBtn{font-size:14px!important;padding:10px 15px!important;min-height:46px}

.stats{display:flex;gap:0;flex-wrap:wrap;margin:20px 0 4px;border-top:1px dashed var(--line);border-bottom:1px dashed var(--line);padding:14px 0}
.stats>div{flex:1 1 0;min-width:130px;padding:0 18px;border-left:1px dashed var(--line)}
.stats>div:first-child{padding-left:0;border-left:0}
.stats b{font:700 34px/1.05 ui-monospace,SFMono-Regular,Menlo,monospace;display:block;letter-spacing:-.04em;font-variant-numeric:tabular-nums;color:var(--ink)}
.stats span{color:var(--mute);font-size:13px}
.stats .up{color:var(--ink)}
.bars{display:flex;align-items:flex-end;gap:12px;height:176px;padding:24px 4px 0;margin:18px 0 0;border-bottom:2px dashed var(--line);overflow-x:auto;overflow-y:hidden;scroll-snap-type:x proximity;scroll-behavior:smooth;-webkit-overflow-scrolling:touch;overscroll-behavior-x:contain;scrollbar-width:thin}
.bar{flex:0 0 58px;scroll-snap-align:end;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;gap:6px;height:100%}
.bar i{display:block;width:100%;max-width:44px;background:var(--bar);border-radius:2px 2px 0 0;transition:height .4s ease}
.bar.hot i{background:var(--ink)}
.bar b{font:600 12px/1.3 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--ink2);white-space:nowrap;font-variant-numeric:tabular-nums}
.bar span{font:500 11px/1.3 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--mute);white-space:nowrap;font-variant-numeric:tabular-nums}
.bar.hot span{color:var(--ink);font-weight:700}
.bar.hot span::after{content:" · now";color:var(--warn);font-weight:700}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--page);border:1px dashed var(--line);padding:18px 20px;border-radius:6px;font:13.5px/1.65 ui-monospace,SFMono-Regular,Menlo,monospace;margin:16px 0 0;color:var(--ink2)}
.how{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:24px;margin:44px 0 0}
.how div{border-top:2px dashed var(--ink);padding-top:14px}.how b{display:block;margin-bottom:6px;font-size:14px;color:var(--ink)}.how p{margin:0;color:var(--mute);font-size:13px;line-height:1.5}
.foot{color:var(--mute);font-size:12px;margin-top:44px;border-top:1px solid var(--line);padding-top:18px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}

/* Santa mode: same slip, printed in pine and red with lights and snow. */
body[style*="253, 246, 236"]{--ink:#1d3f2d;--ink2:#2f513c;--mute:#4f6153;--line:#dfd2bc;--paper:#fffdf7;--page:#fdf6ec;--warn:#a62720;--bar:#c9d6c3;--soft:#eef3e8}
body[style*="253, 246, 236"]::before{content:"";position:absolute;inset:0;z-index:0;pointer-events:none;opacity:.5;
 background-image:radial-gradient(circle,#ffffff 0 1.2px,transparent 1.7px),radial-gradient(circle,#ffffff 0 1px,transparent 1.5px),radial-gradient(circle,#ffffff 0 .8px,transparent 1.3px);
 background-size:132px 170px,98px 128px,174px 206px;background-position:12px 22px,60px 70px,90px 30px}
.hero::after{display:none}
body[style*="253, 246, 236"] .hero::after{content:"";display:block;height:9px;margin-top:22px;
 background-image:radial-gradient(circle,#a62720 0 3.2px,transparent 3.7px),radial-gradient(circle,#d7a940 0 3.2px,transparent 3.7px),radial-gradient(circle,#1f5a3a 0 3.2px,transparent 3.7px);
 background-size:24px 9px,24px 9px,24px 9px;background-position:0 0,8px 0,16px 0;background-repeat:repeat-x}
body[style*="253, 246, 236"] #memStatus{border-color:var(--pine);color:var(--ink)}
body[style*="253, 246, 236"] #memStatus::before{background:var(--pine)}
body[style*="253, 246, 236"] .card::before{border-left-color:#d8c7ab}
body[style*="253, 246, 236"] #santaBtn{background:var(--sred)!important;border-color:var(--sred)!important;color:#fff!important}
body[style*="253, 246, 236"] #dlBtn{background:var(--paper)!important;color:var(--ink)!important;border:1px solid var(--line)!important}
body[style*="253, 246, 236"] .bar.hot i{background:var(--pine)}
body[style*="253, 246, 236"] .bar.hot span::after{color:var(--sred)}
body[style*="253, 246, 236"] select,body[style*="253, 246, 236"] input,body[style*="253, 246, 236"] textarea{border-color:#cbb99b!important}
body[style*="253, 246, 236"] .how div{border-top-color:var(--pine)}

@media(max-width:560px){
.wrap{padding:26px 16px 56px}
h1{font-size:36px}
.hero{margin:24px 0 22px}
.lede{font-size:16px}
.eyebrow{flex-basis:100%;white-space:nowrap}
.card{padding:20px 16px 20px 28px}
.card::before{left:13px;top:10px;bottom:10px}
#reviewOut>div{gap:8px}
#reviewOut div[style*="text-align:right"] b{font-size:22px}
.stats>div{padding:0 12px}
.stats b{font-size:28px}
.bar{flex-basis:54px}
}
</style></head><body><div class=wrap>
<div class=topbar style="display:flex;justify-content:space-between;align-items:center">
<p class=eyebrow style="margin:0">Fly.io Hack-mas 2026</p>
<span style="display:flex;gap:8px;align-items:center">
<button id=santaBtn onclick=toggleSanta() aria-pressed=false
style="white-space:nowrap;padding:12px 16px;border-radius:999px;border:1px solid #d8d8d2;background:#fff;color:#16161a;font-weight:600;cursor:pointer">🎅 Santa mode</button>
<select id=lang onchange=setLang(this.value) aria-label="Language">
<option value=en>English</option><option value=es>Español</option><option value=ja>日本語</option></select></span></div>
<header class=hero><h1>Bill Negotiator</h1>
<p id=memStatus>Checking memory...</p><p class=lede>A personal agent that lives on a Sprite, remembers every bill you record, detects price increases across months, and builds your negotiation case from that history.</p></header>
<div class=card id=reviewCard><h3 id=tReview>Agent review</h3>
<p id=tReviewSub>The agent checks every provider on its own and flags what needs negotiating.</p>
<div id=reviewOut>Checking...</div></div>
<div class=card><h3 id=tBuild>Build a negotiation case</h3><p id=tBuildP>Demo history is loaded so you can try the agent right away.</p>
<div class=row><input id=np placeholder="Provider" value="Internet"><button id=nb onclick=neg()>Build my case</button></div>
<div id=stats></div><div id=chart></div><div class=row style="margin-top:14px">
<button id=copyBtn disabled onclick=copyScript()>Copy script</button>
<button id=dlBtn disabled onclick=downloadCase() style="background:#fff;color:#16161a;border:1px solid #d8d8d2">Download case</button></div>
<pre id=out>Press Build my case to see the agent reason from its recorded history.</pre></div>
<div class=card><h3 id=tPaste>Paste a bill</h3>
<p id=tPasteP>Paste the text of a bill email or receipt. The agent reads the provider, month and amount itself.</p>
<textarea id=paste rows=4 placeholder="e.g. Your Internet bill for December 2026 is 135,000" style="width:100%;box-sizing:border-box;padding:12px 14px;border-radius:9px;border:1px solid #d8d8d2;font-size:15px;font-family:inherit"></textarea>
<div class=row style="margin-top:10px"><button id=pb onclick=parsePaste()>Read and record</button></div>
<p id=parseOut style="margin:12px 0 0;color:#44444e"></p></div>
<div class=card><h3 id=tRecord>Record a bill</h3><p id=tRecordP>Stored on the Sprite disk and in Pinecone, through a Sprites connector. No provider key ever enters the Sprite.</p>
<div class=row><input id=p placeholder="Provider, e.g. Internet"><label style="display:flex;flex-direction:column;gap:4px;font-size:13px;color:#6b6b76"><span id=tBillMonth>Bill month</span><input id=m type=month aria-label="Bill month"></label>
<input id=a placeholder="Amount" type=number><button id=rb onclick=add()>Record</button></div></div>
<div class=card><h3 id=tProvider>Provider settings</h3>
<p id=tProviderP>Due day and a competitor offer. The agent flags bills due this week and names the competitor price in your script.</p>
<div class=row><input id=pp placeholder="Provider" value="Internet">
<input id=pd placeholder="Due day (1-28)" type=number min=1 max=28>
<input id=pc placeholder="Competitor name"><input id=pcp placeholder="Competitor price" type=number>
<button id=psb onclick=saveProvider()>Save</button></div>
<p id=providerOut style="margin:12px 0 0;color:#44444e"></p></div>
<div class=card><h3 id=tOutcome>Record a negotiation outcome</h3><p id=tOutcomeP>The agent learns. Failed arguments are never suggested twice.</p>
<div class=row><input id=op placeholder="Provider" value="Internet"><input id=oa placeholder="Argument you used">
<select id=oo><option value=won>Won</option><option value=failed>Failed</option></select>
<input id=os placeholder="Saved amount" type=number><button id=ob onclick=outcome()>Record outcome</button></div></div>
<div class=how>
<div><b>Runtime</b><p>One Python file on a Fly.io Sprite. Standard library only, nothing to install.</p></div>
<div><b>How the script is built</b><p>Every number comes from your recorded bills. The script is filled from templates, so no figure is invented.</p></div>
<div><b>Source</b><p>github.com/mxn-11/bill-negotiator · MIT license.</p></div>
</div>
<p class=foot>Built during Hack-mas, 26 December 2026 to 1 January 2027. One Python file, standard library only.</p>
</div>
<script>
const T={en:{title:"Bill Negotiator",lede:"A personal agent that lives on a Sprite, remembers every bill you record, detects price increases across months, and builds your negotiation case from that history.",record:"Record a bill",recordP:"Stored on the Sprite disk and in Pinecone, through a Sprites connector. No provider key ever enters the Sprite.",build:"Build a negotiation case",buildP:"Demo history is loaded so you can try the agent right away.",outcome:"Record a negotiation outcome",outcomeP:"The agent learns. Failed arguments are never suggested twice.",press:"Press Build my case to see the agent reason from its recorded history.",months:"months remembered",since:"since you started",last:"last month",recordBtn:"Record",buildBtn:"Build my case",outcomeBtn:"Record outcome",prov:"Provider, e.g. Internet",amount:"Amount",arg:"Argument you used",saved:"Saved amount",won:"Won",failed:"Failed",how1t:"Runtime",how1:"One Python file on a Fly.io Sprite. Standard library only, nothing to install.",how2t:"How the script is built",how2:"Every number comes from your recorded bills. The script is filled from templates, so no figure is invented.",how3t:"Source",how3:"github.com/mxn-11/bill-negotiator · MIT license.",foot:"Built during Hack-mas, 26 December 2026 to 1 January 2027. One Python file, standard library only.",review:"Agent review",reviewSub:"The agent checks every provider on its own and flags what needs negotiating.",paste:"Paste a bill",pasteP:"Paste the text of a bill email or receipt. The agent reads the provider, month and amount itself.",pasteBtn:"Read and record",pastePh:"e.g. Your Internet bill for December 2026 is 135,000",provider:"Provider settings",providerP:"Due day and a competitor offer. The agent flags bills due this week and names the competitor price in your script.",save:"Save",copy:"Copy script",download:"Download case",dueIn:"due in",nothingUrgent:"Nothing urgent.",dueNow:"due soon, review now.",totalSaved:"Total saved so far",billMonth:"Bill month",dueDay:"Due day (1-28)",competitor:"Competitor name",competitorPrice:"Competitor price",monthsWord:"months",needsNeg:"Needs negotiating:"},es:{title:"Negociador de Facturas",lede:"Un agente personal que vive en un Sprite, recuerda cada factura que registras, detecta aumentos de precio entre meses y construye tu caso de negociación desde ese historial.",record:"Registrar una factura",recordP:"Guardado en el disco del Sprite y en Pinecone, mediante un conector de Sprites. Ninguna clave entra en el Sprite.",build:"Construir un caso de negociación",buildP:"Historial de demostración cargado para probar el agente al instante.",outcome:"Registrar un resultado",outcomeP:"El agente aprende. Los argumentos fallidos nunca se sugieren dos veces.",press:"Pulsa Construir mi caso para ver al agente razonar desde su historial registrado.",months:"meses recordados",since:"desde que empezaste",last:"el mes pasado",recordBtn:"Registrar",buildBtn:"Construir mi caso",outcomeBtn:"Registrar resultado",prov:"Proveedor, p. ej. Internet",amount:"Importe",arg:"Argumento que usaste",saved:"Importe ahorrado",won:"Ganó",failed:"Falló",how1t:"Ejecución",how1:"Un archivo Python en un Sprite de Fly.io. Solo biblioteca estándar, nada que instalar.",how2t:"Cómo se arma el guion",how2:"Cada cifra sale de tus facturas registradas. El guion se completa con plantillas, así que ninguna cifra se inventa.",how3t:"Código",how3:"github.com/mxn-11/bill-negotiator · licencia MIT.",foot:"Construido durante Hack-mas, del 26 de diciembre de 2026 al 1 de enero de 2027. Un archivo Python, solo biblioteca estándar.",review:"Revisión del agente",reviewSub:"El agente revisa cada proveedor por su cuenta y marca lo que hay que negociar.",paste:"Pegar una factura",pasteP:"Pega el texto de un correo o recibo. El agente lee el proveedor, el mes y el importe.",pasteBtn:"Leer y registrar",pastePh:"p. ej. Tu factura de Internet de diciembre de 2026 es 135.000",provider:"Ajustes del proveedor",providerP:"Día de vencimiento y oferta de un competidor. El agente marca las facturas que vencen esta semana y nombra el precio rival en tu guion.",save:"Guardar",copy:"Copiar guion",download:"Descargar caso",dueIn:"vence en",nothingUrgent:"Nada urgente.",dueNow:"vence pronto, revísalo ahora.",totalSaved:"Total ahorrado hasta ahora",billMonth:"Mes de la factura",dueDay:"Día de vencimiento (1-28)",competitor:"Nombre del competidor",competitorPrice:"Precio del competidor",monthsWord:"meses",needsNeg:"Necesita negociación:"},ja:{title:"請求交渉エージェント",lede:"Sprite 上に住むパーソナルエージェント。記録した請求をすべて覚え、月ごとの値上げを検出し、その履歴から交渉ケースを組み立てます。",record:"請求を記録",recordP:"Sprite のディスクと Pinecone に、Sprites コネクタ経由で保存。プロバイダのキーは Sprite に入りません。",build:"交渉ケースを作成",buildP:"デモ履歴を読み込み済み。すぐに試せます。",outcome:"交渉結果を記録",outcomeP:"エージェントは学習します。失敗した主張は二度と提案されません。",press:"「ケースを作成」を押すと、記録した履歴から推論します。",months:"か月分を記憶",since:"開始以来",last:"先月",recordBtn:"記録",buildBtn:"ケースを作成",outcomeBtn:"結果を記録",prov:"プロバイダ、例:インターネット",amount:"金額",arg:"使った主張",saved:"節約額",won:"成功",failed:"失敗",how1t:"実行環境",how1:"Fly.io Sprite 上の Python ファイル1つ。標準ライブラリのみで、インストール不要。",how2t:"スクリプトの作り方",how2:"数字はすべて記録した請求から取得。テンプレートで組み立てるため、数字を作り出すことはありません。",how3t:"ソース",how3:"github.com/mxn-11/bill-negotiator · MIT ライセンス。",foot:"Hack-mas 期間中(2026年12月26日〜2027年1月1日)に構築。Python ファイル1つ、標準ライブラリのみ。",review:"エージェントレビュー",reviewSub:"エージェントが各プロバイダを自分で確認し、交渉が必要なものを知らせます。",paste:"請求を貼り付け",pasteP:"請求メールや領収書のテキストを貼り付けてください。プロバイダ、月、金額をエージェントが読み取ります。",pasteBtn:"読み取って記録",pastePh:"例:2026年12月のインターネット請求は135,000です",provider:"プロバイダ設定",providerP:"支払日と競合のオファー。今週期限の請求を知らせ、スクリプトに競合価格を入れます。",save:"保存",copy:"スクリプトをコピー",download:"ケースをダウンロード",dueIn:"期限まで",nothingUrgent:"緊急のものはありません。",dueNow:"期限が近いです。今すぐ確認してください。",totalSaved:"これまでの節約合計",billMonth:"請求月",dueDay:"支払日 (1-28)",competitor:"競合名",competitorPrice:"競合価格",monthsWord:"か月",needsNeg:"交渉が必要:"},sa:{title:"Bill Negotiator",lede:"A personal agent that lives on a Sprite, remembers every bill you record, detects price increases across months, and builds your negotiation case from that history.",record:"Record a bill",recordP:"Stored on the Sprite disk and in Pinecone, through a Sprites connector. No provider key ever enters the Sprite.",build:"Build a negotiation case",buildP:"Demo history is loaded so you can try the agent right away.",outcome:"Record a negotiation outcome",outcomeP:"The agent learns. Failed arguments are never suggested twice.",press:"Press Build my case to see the agent reason from its recorded history.",months:"months remembered",since:"since you started",last:"last month",recordBtn:"Record",buildBtn:"Build my case",outcomeBtn:"Record outcome",prov:"Provider, e.g. Internet",amount:"Amount",arg:"Argument you used",saved:"Saved amount",won:"Won",failed:"Failed",how1t:"Runtime",how1:"One Python file on a Fly.io Sprite. Standard library only, nothing to install.",how2t:"How the script is built",how2:"Every number comes from your recorded bills. The script is filled from templates, so no figure is invented.",how3t:"Source",how3:"github.com/mxn-11/bill-negotiator · MIT license.",foot:"Built during Hack-mas, 26 December 2026 to 1 January 2027. One Python file, standard library only.",review:"Agent review",reviewSub:"The agent checks every provider on its own and flags what needs negotiating.",paste:"Paste a bill",pasteP:"Paste the text of a bill email or receipt. The agent reads the provider, month and amount itself.",pasteBtn:"Read and record",pastePh:"e.g. Your Internet bill for December 2026 is 135,000",provider:"Provider settings",providerP:"Due day and a competitor offer. The agent flags bills due this week and names the competitor price in your script.",save:"Save",copy:"Copy script",download:"Download case",dueIn:"due in",nothingUrgent:"Nothing urgent.",dueNow:"due soon, review now.",totalSaved:"Total saved so far",billMonth:"Bill month",dueDay:"Due day (1-28)",competitor:"Competitor name",competitorPrice:"Competitor price",monthsWord:"months",needsNeg:"Needs negotiating:"}};
let L='en',prevLang='en',santaOn=false;
function toggleSanta(){santaOn=!santaOn;
if(santaOn){prevLang=lang.value;setLang('sa');
santaBtn.textContent='🎄 Santa mode: ON';santaBtn.setAttribute('aria-pressed','true');
santaBtn.style.background='#b3261e';santaBtn.style.color='#fff';santaBtn.style.borderColor='#b3261e';
document.body.style.background='#fdf6ec'}
else{setLang(prevLang);lang.value=prevLang;
santaBtn.textContent='🎅 Santa mode';santaBtn.setAttribute('aria-pressed','false');
santaBtn.style.background='#fff';santaBtn.style.color='#16161a';santaBtn.style.borderColor='#d8d8d2';
document.body.style.background='#fafaf8'}}
function setLang(v){L=v;let t=T[v];document.querySelector('h1').textContent=t.title;
document.querySelector('.lede').textContent=t.lede;
tReview.textContent=t.review;tReviewSub.textContent=t.reviewSub;
tPaste.textContent=t.paste;tPasteP.textContent=t.pasteP;pb.textContent=t.pasteBtn;
tRecord.textContent=t.record;tRecordP.textContent=t.recordP;
tBuild.textContent=t.build;tBuildP.textContent=t.buildP;
tProvider.textContent=t.provider;tProviderP.textContent=t.providerP;psb.textContent=t.save;
tOutcome.textContent=t.outcome;tOutcomeP.textContent=t.outcomeP;
copyBtn.textContent=t.copy;dlBtn.textContent=t.download;tBillMonth.textContent=t.billMonth;pp.placeholder=t.prov;pd.placeholder=t.dueDay;pc.placeholder=t.competitor;pcp.placeholder=t.competitorPrice;np.placeholder=t.prov;op.placeholder=t.prov;
paste.placeholder=t.pastePh;loadReview();
out.textContent=t.press;document.documentElement.lang=v;
rb.textContent=t.recordBtn;nb.textContent=t.buildBtn;ob.textContent=t.outcomeBtn;
p.placeholder=t.prov;a.placeholder=t.amount;oa.placeholder=t.arg;os.placeholder=t.saved;
oo.options[0].text=t.won;oo.options[1].text=t.failed;
let how=document.querySelectorAll('.how div');
how[0].querySelector('b').textContent=t.how1t;how[0].querySelector('p').textContent=t.how1;
how[1].querySelector('b').textContent=t.how2t;how[1].querySelector('p').textContent=t.how2;
how[2].querySelector('b').textContent=t.how3t;how[2].querySelector('p').textContent=t.how3;
document.querySelector('.foot').textContent=t.foot}
</script>
<script>
async function post(u,b){let r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});return r.json()}
async function add(){rb.disabled=true;let d=await post('/bill',{provider:p.value,month:m.value,amount:+a.value});rb.disabled=false;
out.textContent='Recorded. Pinecone memory: '+(d.pinecone?'saved':'unavailable')+'. Months on record: '+d.analysis.months+'.'}
async function neg(){nb.disabled=true;out.textContent='Building your case from history...';let d=await post('/negotiate',{provider:np.value});nb.disabled=false;
let a=d.analysis;stats.innerHTML=a.months>1?'<div class=stats><div><b>'+a.months+'</b><span>months remembered</span></div><div><b class=up>+'+a.total_change_pct+'%</b><span>since you started</span></div><div><b class=up>+'+a.change_pct+'%</b><span>last month</span></div></div>':'';
out.textContent=d.script+(d.notes&&d.notes.length?'\\n\\nAgent notes (not part of the script):\\n'+d.notes.join('\\n'):'');copyBtn.disabled=false;dlBtn.disabled=false;let h=d.history||[];let mx=Math.max(...h.map(x=>x.amount),1);
chart.innerHTML=h.length?'<div class=bars>'+h.map((x,i)=>'<div class="bar'+(i==h.length-1?' hot':'')+'"><b>'+Math.round(x.amount/1000)+'k'+'</b><i style="height:'+Math.round(x.amount/mx*84)+'px"></i><span>'+x.month+'</span></div>').join('')+'</div>':''}
async function outcome(){ob.disabled=true;await post('/outcome',{provider:op.value,argument:oa.value,outcome:oo.value,saved:+os.value||0});ob.disabled=false;
out.textContent='Outcome recorded. Build the case again to see what the agent learned.';loadReview()}
async function loadReview(){let r=await fetch('/review');let d=await r.json();
let rows=d.providers.map(a=>'<div style="display:flex;justify-content:space-between;gap:12px;padding:10px 0;border-top:1px solid #eee"><div><b>'+a.provider+'</b> <span style="color:#6b6b76">'+(a.months||0)+' '+T[L].monthsWord+'</span>'+(a.anomaly?' <span style="color:#b3261e;font-weight:600">anomaly</span>':'')+(a.due_in_days!==undefined&&a.due_in_days<=7?' <span style="color:#b3261e;font-weight:600">due in '+a.due_in_days+'d</span>':'')+'</div><div style="text-align:right"><b class="'+(a.change_pct>0?'up':'')+'">'+(a.change_pct!==undefined?(a.change_pct>0?'+':'')+a.change_pct+'%':'')+'</b> <span style="color:#6b6b76">'+a.status+(a.forecast_next?' · next ~'+Math.round(a.forecast_next/1000)+'k':'')+'</span></div></div>').join('');
let t=T[L];let urgent=d.due_soon&&d.due_soon.length;
reviewOut.innerHTML=rows+'<p style="margin:14px 0 0;color:#44444e">'+(d.alerts.length?t.needsNeg+' <b>'+d.alerts.join(', ')+'</b>. ':urgent?'<b>'+d.due_soon.join(', ')+'</b> '+t.dueNow+' ':t.nothingUrgent+' ')+t.totalSaved+': <b>'+d.total_saved.toLocaleString()+'</b>.</p>'}
loadReview();
async function saveProvider(){psb.disabled=true;
await post('/provider',{provider:pp.value,due_day:+pd.value||null,competitor:pc.value||null,competitor_price:+pcp.value||null});
providerOut.textContent='Saved. The review above now watches the due date.';
psb.disabled=false;loadReview()}
function copyScript(){navigator.clipboard.writeText(out.textContent.split('\\n\\nAgent notes')[0]);
copyBtn.textContent='Copied';setTimeout(()=>copyBtn.textContent='Copy script',1500)}
function downloadCase(){let blob=new Blob([out.textContent.split('\\n\\nAgent notes')[0]],{type:'text/plain'});
let a=document.createElement('a');a.href=URL.createObjectURL(blob);
a.download='negotiation-case.txt';a.click()}
async function parsePaste(){pb.disabled=true;parseOut.textContent='Reading...';
let d=await post('/parse',{text:paste.value});
if(!d.amount){parseOut.textContent='Could not find an amount in that text. Check it and try again.';pb.disabled=false;return}
let r=await post('/bill',{provider:d.provider,month:d.month,amount:d.amount});
parseOut.textContent='Read: '+d.provider+', '+d.month+', '+d.amount.toLocaleString()+' - recorded'+(r.pinecone?' and remembered in Pinecone.':' locally.');
pb.disabled=false;loadReview()}
fetch('/memory-status').then(r=>r.json()).then(d=>{
memStatus.textContent=d.connected?
'Memory: Pinecone connected via Sprites gateway · index '+d.index+' · '+d.local_records+' records remembered · no key in the Sprite':
'Memory: local-only mode, connector unreachable. Agent keeps working from disk · '+d.local_records+' records remembered'});
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.path == "/health": return self.send_json({"ok": True})
        if self.path == "/memory-status":
            return self.send_json(memory_status(db()))
        if self.path == "/review":
            return self.send_json(review(db()))
        if self.path == "/bills":
            c = db(); rows = [dict(r) for r in c.execute("SELECT * FROM bills ORDER BY provider, month")]
            return self.send_json({"bills": rows})
        body = PAGE.encode()
        self.send_response(200); self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(n) or b"{}")
        c = db(); now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        if self.path == "/parse":
            return self.send_json(parse_bill_text(data.get("text", "")))
        if self.path == "/bill":
            c.execute("INSERT INTO bills(provider,month,amount,note,created) VALUES(?,?,?,?,?)",
                      (data["provider"], data["month"], data["amount"], data.get("note", ""), now))
            c.commit()
            try:
                ok = remember(f"{data['provider']} bill {data['month']}: {data['amount']}",
                            {"provider": data["provider"], "month": data["month"]})
            except Exception:
                ok = False
            return self.send_json({"recorded": True, "pinecone": ok, "stored_locally": True,
                "memory_mode": "full" if ok else "local-only",
                                   "analysis": analyze(c, data["provider"])})
        if self.path == "/provider":
            c.execute("INSERT INTO providers(provider,due_day,competitor,competitor_price) "
                      "VALUES(?,?,?,?) ON CONFLICT(provider) DO UPDATE SET "
                      "due_day=excluded.due_day, competitor=excluded.competitor, "
                      "competitor_price=excluded.competitor_price",
                      (data["provider"], data.get("due_day"), data.get("competitor"),
                       data.get("competitor_price")))
            c.commit()
            return self.send_json({"saved": True})
        if self.path == "/negotiate":
            a = analyze(c, data["provider"])
            row = c.execute("SELECT competitor, competitor_price FROM providers "
                            "WHERE provider=?", (data["provider"],)).fetchone()
            comp = (row[0], row[1]) if row else (None, None)
            return self.send_json({"analysis": a, "script": script(a, *comp), "notes": internal_notes(a), "history": history(c, data["provider"]),
                                   "recalled": _safe_recall(data["provider"])})
        if self.path == "/outcome":
            c.execute("INSERT INTO negotiations(provider,argument,outcome,saved,created) VALUES(?,?,?,?,?)",
                      (data["provider"], data["argument"], data["outcome"], data.get("saved", 0), now))
            c.commit()
            try:
                remember(f"Negotiation {data['provider']}: {data['argument']} -> {data['outcome']}",
                            {"provider": data["provider"], "outcome": data["outcome"]})
            except Exception:
                pass
            return self.send_json({"recorded": True})
        self.send_json({"error": "not found"}, 404)
    def log_message(self, *a): pass

if __name__ == "__main__":
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), H).serve_forever()
