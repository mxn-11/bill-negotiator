"""Tests for analysis, script, outcome learning and bill parsing.
Run: python3 test_app.py"""
import importlib.util, os, sqlite3, tempfile

os.environ["PINECONE_GATEWAY"] = "http://127.0.0.1:9/unreachable"
spec = importlib.util.spec_from_file_location(
    "app", os.path.join(os.path.dirname(__file__), "app.py"))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)
app.DB = os.path.join(tempfile.mkdtemp(), "test.db")

c = app.db()
for month, amount in [("2026-10", 100000), ("2026-11", 110000), ("2026-12", 135000)]:
    c.execute("INSERT INTO bills(provider,month,amount) VALUES('Internet',?,?)", (month, amount))
c.commit()

a = app.analyze(c, "Internet")
assert a["months"] == 3 and a["change_pct"] == 22.7 and a["total_change_pct"] == 35.0, a

s = app.script(a)
assert "100,000" in s and "135,000" in s and "35.0%" in s, s

c.execute("INSERT INTO negotiations(provider,argument,outcome,saved) "
          "VALUES('Internet','threatened to cancel','failed',0)")
c.execute("INSERT INTO negotiations(provider,argument,outcome,saved) "
          "VALUES('Internet','asked for loyalty price','won',20000)")
c.commit()
a2 = app.analyze(c, "Internet")
assert a2["failed_arguments"] == ["threatened to cancel"], a2
assert a2["won_count"] == 1 and a2["total_saved"] == 20000, a2
assert "threatened to cancel" not in app.script(a2)
assert any("threatened to cancel" in n for n in app.internal_notes(a2))

r = app.review(c)
assert r["alerts"] == ["Internet"], r
assert r["providers"][0]["forecast_next"] > 135000, r
assert r["total_saved"] == 20000, r

p = app.parse_bill_text("Tagihan IndiHome Desember 2026 sebesar Rp135.000")
assert p["provider"] == "Indihome" and p["month"] == "2026-12" and p["amount"] == 135000, p
p2 = app.parse_bill_text("Your Netflix bill for January 2027 is Rp186.000")
assert p2["provider"] == "Netflix" and p2["month"] == "2027-01" and p2["amount"] == 186000, p2
assert app.parse_bill_text("no numbers here")["amount"] is None

status = app.memory_status(c)
assert status["connected"] is False and status["key_in_sprite"] is False, status
assert "local-only" in status["mode"], status

print("all tests passed")

# page JS must parse: extract scripts and check with node when available
import re, shutil, subprocess
scripts = re.findall(r"<script>(.*?)</script>", app.PAGE, flags=re.S)
assert scripts, "no script in PAGE"
for i, js in enumerate(scripts):
    assert "'\n" not in js.replace("\\n", ""), f"bare newline in JS string, script {i}"
    if shutil.which("node"):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(js); path = f.name
        r = subprocess.run(["node", "--check", path], capture_output=True)
        assert r.returncode == 0, r.stderr.decode()[:400]
print("page JS parses")
