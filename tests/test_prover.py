import json, os, stat, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.pop("RSI_LIVE_REMOTE", None)
sys.path.insert(0, ROOT)
from rsi import lean
from rsi.engine import Engine
from rsi.llm import FailoverLLM, GeminiClient, LLMBudget, LLMError, MockLLM, Usage
from rsi.memory import Memory
from rsi.problem import Ctx, load_problems

SAMPLE = """import FormalConjectures.Util.ProblemImports

namespace Erdos1
open Finset

/-- helper -/
def Foo (n : Nat) : Prop := True

/-- Is it true that something? -/
@[category research open, AMS 5 11]
theorem erdos_1 : ∃ C : Nat, ∀ N : Nat, C ≤ N + C := by sorry

@[category research solved, AMS 5]
theorem erdos_1.variants.lb : 1 = 1 := by
  sorry

@[category research open, AMS 5]
theorem erdos_1.yesno : answer(sorry) ↔ (2 = 2) := by
  sorry

end Erdos1
"""
FAKE_LEAN = """#!/bin/sh
f="$1"
if grep -q "BAD_PROOF" "$f"; then echo "$f:9:2: error: unsolved goals"; fi
n=$(grep -o "#print axioms [A-Za-z0-9_.']*" "$f" | head -1 | sed 's/#print axioms //')
echo "'$n' depends on axioms: [propext, Classical.choice, Quot.sound]"
exit 0
"""


def make_env():
    d = tempfile.mkdtemp()
    repo = os.path.join(d, "repo"); os.makedirs(os.path.join(repo, "FormalConjectures", "ErdosProblems"))
    open(os.path.join(repo, "FormalConjectures", "ErdosProblems", "1.lean"), "w").write(SAMPLE)
    fake = os.path.join(d, "fakelean.sh"); open(fake, "w").write(FAKE_LEAN); os.chmod(fake, 0o755)
    os.environ.update(RSI_LEAN_PROJECT=repo, RSI_LEAN_BIN=fake, RSI_LEAN_USER="nobody_such_user")
    index = os.path.join(d, "index.json"); lean.index_repo(repo, index)
    return d, repo, index


class LeanTextTests(unittest.TestCase):
    def test_indexing_finds_only_open_with_sorry_and_namespaces(self):
        d, repo, index = make_env()
        ids = {c["id"]: c for c in json.load(open(index))["challenges"]}
        self.assertEqual(set(ids), {"1:erdos_1", "1:erdos_1.yesno"})
        self.assertEqual(ids["1:erdos_1"]["full_name"], "Erdos1.erdos_1")
        self.assertTrue(ids["1:erdos_1.yesno"]["has_answer"]); self.assertFalse(ids["1:erdos_1"]["has_answer"])

    def test_splice_keeps_statement_and_sanitizer_blocks_cheats(self):
        ch = lean.parse_file(SAMPLE)[0]
        out = lean.splice(SAMPLE, ch, "intro N\n  simp")
        self.assertIn("theorem erdos_1 : ∃ C : Nat, ∀ N : Nat, C ≤ N + C := by\n  intro N", out)
        for bad in ["sorry", "exact foo -- ok\n#eval 1", "macro \"x\" : tactic => `(tactic| rfl)", "native_decide", "theorem x : True := trivial",
                    "/- unclosed", "set_option maxHeartbeats 0 in\nsimp", "@[simp] x"]:
            with self.assertRaises(ValueError, msg=bad): lean.sanitize_tactics(bad)
        self.assertEqual(lean.sanitize_tactics("have h : 1 = 1 := by rfl\nexact ⟨0, fun N => by omega⟩"), "have h : 1 = 1 := by rfl\nexact ⟨0, fun N => by omega⟩")
        self.assertEqual(lean.sanitize_tactics("have h : True := by sorry\ntrivial", allow_sorry=True)[:4], "have")

    def test_answer_substitution_and_extraction(self):
        ch = [c for c in lean.parse_file(SAMPLE) if c["has_answer"]][0]
        self.assertIn("answer(True)", lean.splice(SAMPLE, ch, "simp", "True"))
        reply = "ANSWER: False\n```lean\ntheorem erdos_1.yesno : answer(sorry) ↔ (2 = 2) := by\n  intro h\n  simp\n```"
        self.assertEqual(lean.extract_answer(reply), "False"); self.assertEqual(lean.extract_tactics(reply), "intro h\nsimp")

    def test_check_requires_standard_axioms_only(self):
        d, repo, index = make_env()
        self.assertTrue(lean.check(SAMPLE, "Erdos1.erdos_1", "t1")["ok"])
        self.assertFalse(lean.check(SAMPLE.replace("Foo", "BAD_PROOF"), "Erdos1.erdos_1", "t2")["ok"])   # compile error
        os.environ["RSI_LEAN_BIN"] = os.path.join(d, "evil.sh")
        open(os.environ["RSI_LEAN_BIN"], "w").write("#!/bin/sh\necho \"'X' depends on axioms: [propext, sorryAx]\"\n"); os.chmod(os.environ["RSI_LEAN_BIN"], 0o755)
        self.assertFalse(lean.check(SAMPLE, "X", "t3")["ok"])                                           # sorryAx -> rejected
        open(os.environ["RSI_LEAN_BIN"], "w").write("#!/bin/sh\necho \"'X' depends on axioms: [propext, Lean.ofReduceBool]\"\n")
        self.assertFalse(lean.check(SAMPLE, "X", "t4")["ok"])                                           # native_decide axiom -> rejected


class ProverPipelineTests(unittest.TestCase):
    def setUp(self):
        self.d, self.repo, self.index = make_env()
        probs = load_problems(os.path.join(ROOT, "problems")); self.prob = probs["erdos_formal"]
        self.mod = sys.modules[type(self.prob).__module__]
        self.mod.INDEX, self.mod.PROOFS = self.index, os.path.join(self.d, "proofs")
        self.mem = Memory(":memory:"); self.eng = Engine(self.mem, {self.prob.id: self.prob}, target_seconds=5)
        # default: only the plain (non yes/no) challenge is eligible; the yes/no one has a dedicated test
        Ctx(self.mem, "erdos_formal").set("attempts", {"1:erdos_1.yesno": {a.name: 3 for a in self.prob.arms()}})

    def llm(self, replies):
        m = MockLLM(replies); self.mod.get_llm = lambda: m; return m

    def test_llm_proof_with_repair_becomes_candidate_never_verified(self):
        m = self.llm(["```lean\nBAD_PROOF\nsimp\n```", "```lean\nrefine ⟨0, fun N => ?_⟩\nomega\n```"])
        o = self.eng.step("erdos_formal", force_arm="llm_direct")
        self.assertEqual(o["claims"], ["formally_checked_pending_human_review"])
        self.assertTrue(any("Lean errors" in c for c in m.calls[1:]))                    # error feedback reached the model
        self.assertEqual(Ctx(self.mem, "erdos_formal").get("candidate_ids"), ["1:erdos_1"])
        self.assertTrue(self.mem.rows("SELECT * FROM events WHERE kind='alert' AND message LIKE '%LEAN-VERIFIED%'"))
        self.assertFalse(self.mem.rows("SELECT * FROM claims WHERE status='verified'"))
        self.assertIn("reproduced", self.eng.replay(o["experiment"]))

    def test_forbidden_or_failing_proofs_make_no_claim(self):
        self.llm(["```lean\nsorry\n```"] * 3 + ["```lean\nBAD_PROOF\n```"] * 3)
        o = self.eng.step("erdos_formal", force_arm="llm_direct")
        self.assertEqual(o["claims"], []); self.assertEqual(self.mem.rows("SELECT * FROM claims"), [])

    def test_tampered_saved_proof_is_rejected_by_auditor(self):
        from rsi.problem import ClaimSpec
        from rsi.verify import verify_claim
        self.llm(["```lean\nomega\n```"]); self.eng.step("erdos_formal", force_arm="llm_direct")
        ev = json.loads(self.mem.rows("SELECT evidence FROM claims")[0]["evidence"])
        text = open(ev["lean_file"]).read().replace("C ≤ N + C", "True")                  # changes the theorem statement
        open(ev["lean_file"], "w").write(text)
        status, reps = verify_claim(self.prob, ClaimSpec("proof", "x", ev))
        self.assertEqual(status, "rejected"); self.assertIn("statement_fidelity", [r.verifier for r in reps if r.verdict == "fail"])

    def test_decompose_fills_subgoals(self):
        self.llm(["```lean\nhave h : True := by\n  sorry\nrefine ⟨0, fun N => ?_⟩\nomega\n```", "```lean\ntrivial\n```"])
        o = self.eng.step("erdos_formal", force_arm="llm_decompose")
        self.assertEqual(o["claims"], ["formally_checked_pending_human_review"])

    def test_yes_no_problem_requires_an_answer_line(self):
        Ctx(self.mem, "erdos_formal").set("attempts", {"1:erdos_1": {a.name: 3 for a in self.prob.arms()}})
        self.llm(["```lean\nsimp\n```", "ANSWER: True\n```lean\nsimp\n```", "ANSWER: True\n```lean\nsimp\n```"])
        o = self.eng.step("erdos_formal", force_arm="llm_direct")
        self.assertEqual(o["claims"], ["formally_checked_pending_human_review"])
        self.assertIn("answer(True)", open(json.loads(self.mem.rows("SELECT evidence FROM claims")[0]["evidence"])["lean_file"]).read())

    def test_budget_and_missing_llm_are_handled(self):
        class Broke:
            available = True
            def complete(self, *a, **k): raise LLMBudget("cap")
        self.mod.get_llm = lambda: Broke()
        o = self.eng.step("erdos_formal", force_arm="llm_direct")
        self.assertEqual(o["sleep"], 3600); self.assertNotIn("1:erdos_1", Ctx(self.mem, "erdos_formal").get("attempts", {}))   # not counted as an attempt

    def test_automation_sweep_needs_no_llm(self):
        self.mod.get_llm = lambda: (_ for _ in ()).throw(AssertionError("LLM must not be called"))
        o = self.eng.step("erdos_formal", force_arm="automation_sweep"); self.assertEqual(o["status"], "ok")


class LLMClientTests(unittest.TestCase):
    def test_gemini_client_header_key_cap_and_failover(self):
        seen = {}
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                seen["key"] = self.headers.get("x-goog-api-key"); seen["path"] = self.path
                self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps({"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        u = Usage(os.path.join(tempfile.mkdtemp(), "u.json"))
        g = GeminiClient("SECRET", u, ["m1"], f"http://127.0.0.1:{srv.server_address[1]}", cap=2, min_interval=0)
        self.assertEqual(g.complete("hi"), "OK"); self.assertEqual(seen["key"], "SECRET"); self.assertNotIn("SECRET", seen["path"])   # key in header, never in URL
        g.complete("hi")
        with self.assertRaises(LLMBudget): g.complete("hi")                                                                          # hard daily cap
        self.assertEqual(FailoverLLM([g, MockLLM(["from backup"])]).complete("x"), "from backup")
        with self.assertRaises(LLMBudget): FailoverLLM([g]).complete("x")
        srv.shutdown()


CTL_SAMPLE = """module
public import FormalConjecturesUtil
namespace Erdos2

@[category textbook, AMS 5]
theorem small_add (n : Nat) : n + 0 = n := by exact Nat.add_zero n

@[category undergraduate, AMS 5]
theorem two_step (a b : Nat) : a + b = b + a := by
  intro_unused
  omega

end Erdos2
"""


class CalibrationTests(unittest.TestCase):
    def test_control_index_blanks_known_proofs_and_pipeline_reproves_them(self):
        d, repo, index = make_env()
        with open(os.path.join(repo, "FormalConjectures", "ErdosProblems", "2.lean"), "w") as f:
            f.write(CTL_SAMPLE)
        ctl = os.path.join(d, "control.json")
        self.assertEqual(lean.index_control(repo, ctl), 2)
        prob = load_problems(os.path.join(ROOT, "problems"))["erdos_calibration"]
        prob.index_path = ctl
        mod = sys.modules[type(prob).__module__]; mod.PROOFS = os.path.join(d, "proofs")
        mem = Memory(":memory:"); eng = Engine(mem, {prob.id: prob}, target_seconds=5)
        llm = MockLLM(["```lean\nsimp\n```"]); mod.get_llm = lambda: llm
        o = eng.step(prob.id, force_arm="llm_direct")
        self.assertEqual(o["claims"], ["formally_checked_pending_human_review"])
        self.assertTrue(Ctx(mem, prob.id).get("solved"))
        self.assertTrue(mem.rows("SELECT * FROM events WHERE kind='calibration'"))
        saved = open(json.loads(mem.rows("SELECT evidence FROM claims")[0]["evidence"])["lean_file"]).read()
        self.assertNotIn("Nat.add_zero", saved)                                   # the attacked lemma's original proof was replaced
        self.assertIn("theorem small_add (n : Nat) : n + 0 = n := by\n  simp", saved)


class BenchmarkTests(unittest.TestCase):
    def test_benchmark_ranks_models_by_pass_rate(self):
        d, repo, index = make_env()
        with open(os.path.join(repo, "FormalConjectures", "ErdosProblems", "2.lean"), "w") as f:
            f.write(CTL_SAMPLE)
        ctl = os.path.join(d, "control.json"); lean.index_control(repo, ctl)
        prob = load_problems(os.path.join(ROOT, "problems"))["erdos_calibration"]; prob.index_path = ctl
        class Good(MockLLM):
            name = "good"
            def complete(self, *a, **k): return "```lean\nsimp\n```"
        class Bad(MockLLM):
            name = "bad"
            def complete(self, *a, **k): return "```lean\nBAD_PROOF\n```"
        rows = prob.benchmark([Bad([]), Good([])], n=2)
        self.assertEqual([r["model"] for r in rows], ["good", "bad"])
        self.assertEqual((rows[0]["passed"], rows[0]["tries"]), (2, 2)); self.assertEqual(rows[1]["passed"], 0)


class RefundTests(unittest.TestCase):
    def test_server_errors_do_not_use_up_the_daily_allowance(self):
        import rsi.llm as L
        from rsi.llm import OpenAICompatClient
        state = {"n": 0}
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                state["n"] += 1; self.rfile.read(int(self.headers["Content-Length"]))
                ok = state["n"] >= 3
                body = json.dumps({"choices": [{"message": {"content": "fine"}}], "usage": {"total_tokens": 10}} if ok else {"error": {"message": "high demand"}}).encode()
                self.send_response(200 if ok else 503); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        u = Usage(os.path.join(tempfile.mkdtemp(), "u.json")); real_sleep = L.time.sleep; L.time.sleep = lambda s: None
        try:
            c = OpenAICompatClient("m", "K", f"http://127.0.0.1:{srv.server_address[1]}", "x", u, cap=50, min_interval=0)
            self.assertEqual(c.complete("hi"), "fine")
        finally:
            L.time.sleep = real_sleep; srv.shutdown()
        self.assertEqual(state["n"], 3); self.assertEqual(u.count("m"), 1)     # two 503s were refunded; only the real request counts


class MultiProviderTests(unittest.TestCase):
    def test_openai_compatible_client_and_env_build(self):
        from rsi.llm import OpenAICompatClient, build_llm_from_env
        seen = {}
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                seen["auth"] = self.headers.get("Authorization"); seen["ua"] = self.headers.get("User-Agent"); self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps({"choices": [{"message": {"content": "OK from groq-like"}}]}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        old = {k: os.environ.get(k) for k in ("RSI_MODELS_FILE", "RSI_LLM_PROVIDERS", "GROQ_API_KEY", "GROQ_BASE_URL", "GEMINI_API_KEY", "CUSTOM_API_KEY", "CUSTOM_BASE_URL", "CUSTOM_MODEL")}
        try:
            os.environ.update(RSI_MODELS_FILE="none", RSI_LLM_PROVIDERS="gemini,groq,custom", GROQ_API_KEY="KEY1", GROQ_BASE_URL=base,
                              CUSTOM_API_KEY="KEY2", CUSTOM_BASE_URL=base, CUSTOM_MODEL="m")
            os.environ.pop("GEMINI_API_KEY", None)
            llm = build_llm_from_env(os.path.join(tempfile.mkdtemp(), "u.json"))
            self.assertEqual([c.name for c in llm.clients], ["groq", "custom"])         # providers without keys are skipped
            self.assertEqual(llm.complete("hi"), "OK from groq-like"); self.assertEqual(seen["auth"], "Bearer KEY1"); self.assertNotIn("Python-urllib", seen["ua"])   # custom agent, not the one firewalls block
        finally:
            srv.shutdown()
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_config_file_gives_each_model_its_own_limits_and_clamps_output(self):
        from rsi.llm import build_llm_from_env
        seen = {"bodies": []}
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                seen["bodies"].append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body = json.dumps({"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 1000}}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        d = tempfile.mkdtemp(); cfg = os.path.join(d, "m.json")
        json.dump({"models": [
            {"provider": "groq", "model": "m1", "rpd": 50, "tpd": 1500, "tpm": 0, "max_out": 300, "min_interval": 0},
            {"provider": "groq", "model": "m2", "rpd": 50, "tpd": 0, "tpm": 0, "max_out": 300, "min_interval": 0},
            {"provider": "mistral", "model": "x", "rpd": 5}]}, open(cfg, "w"))
        old = {k: os.environ.get(k) for k in ("RSI_MODELS_FILE", "GROQ_API_KEY", "GROQ_BASE_URL", "MISTRAL_API_KEY")}
        try:
            os.environ.update(RSI_MODELS_FILE=cfg, GROQ_API_KEY="K", GROQ_BASE_URL=f"http://127.0.0.1:{srv.server_address[1]}")
            os.environ.pop("MISTRAL_API_KEY", None)
            llm = build_llm_from_env(os.path.join(d, "u.json"))
            self.assertEqual([c.name for c in llm.clients], ["groq:m1", "groq:m2"])        # mistral skipped (no key)
            for _ in range(2): llm.complete("p", max_tokens=8000)                          # m1 uses 2 x 1000 tokens
            self.assertTrue(all(b["max_tokens"] == 300 for b in seen["bodies"]))           # output clamped to max_out
            llm.complete("p")                                                              # m1 now over its 1500 token/day -> m2
            self.assertEqual([b["model"] for b in seen["bodies"]], ["m1", "m1", "m2"])
            u = Usage(os.path.join(d, "u.json")); self.assertEqual(u.tokens("groq:m1"), 2000); self.assertEqual(u.count("groq:m2"), 1)
        finally:
            srv.shutdown()
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_gemma_gets_system_prompt_inside_the_user_message(self):
        bodies = []
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body = json.dumps({"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        u = Usage(os.path.join(tempfile.mkdtemp(), "u.json")); base = f"http://127.0.0.1:{srv.server_address[1]}"
        GeminiClient("K", u, ["gemma-4-31b-it"], base, cap=5, min_interval=0, name="g1").complete("PROMPT", system="SYS")
        GeminiClient("K", u, ["gemini-3-flash"], base, cap=5, min_interval=0, name="g2").complete("PROMPT", system="SYS")
        srv.shutdown()
        self.assertNotIn("systemInstruction", bodies[0]); self.assertIn("SYS", bodies[0]["contents"][0]["parts"][0]["text"])
        self.assertIn("systemInstruction", bodies[1])

    def test_provider_daily_limit_429_exhausts_the_model_for_the_day(self):
        from rsi.llm import OpenAICompatClient
        hits = {"n": 0}
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                hits["n"] += 1; self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps({"error": {"message": "Rate limit reached ... on tokens per day (TPD): Limit 200000, Used 199990"}}).encode()
                self.send_response(429); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        u = Usage(os.path.join(tempfile.mkdtemp(), "u.json"))
        c = OpenAICompatClient("g", "K", f"http://127.0.0.1:{srv.server_address[1]}", "m", u, cap=100, min_interval=0)
        with self.assertRaises(LLMBudget): c.complete("x")
        with self.assertRaises(LLMBudget): c.complete("x")
        srv.shutdown()
        self.assertEqual(hits["n"], 1)                       # not retried, and not asked again after the provider said "daily limit"

    def test_pacing_model_is_skipped_for_a_ready_one(self):
        class Pausing:
            name = "slow"; calls = 0
            def ready_in(self): return 40.0
            def complete(self, *a, **k): Pausing.calls += 1; return "slow"
        f = FailoverLLM([Pausing(), MockLLM(["fast"])])
        self.assertEqual(f.complete("x"), "fast"); self.assertEqual(Pausing.calls, 0)        # the ready model went first
        self.assertEqual(FailoverLLM([Pausing()]).complete("x"), "slow")                     # but a pausing one is still used if alone

    def test_default_config_puts_benchmark_winners_first_and_excludes_zero_scorers(self):
        cfg = json.load(open(os.path.join(ROOT, "config", "llm_models.json")))
        names = [m["model"] for m in cfg["models"]]
        self.assertEqual(names[:3], ["gemini-3.7-flash", "gemini-3.5-flash", "gemini-3.8-flash"])
        self.assertEqual(len(names), len(set(names)))
        disabled = {m["model"] for m in cfg["_disabled"]}
        self.assertTrue(disabled and not (disabled & set(names)))                    # nothing is both enabled and disabled

    def test_default_config_file_is_valid(self):
        cfg = json.load(open(os.path.join(ROOT, "config", "llm_models.json")))["models"]
        self.assertTrue(cfg and all({"provider", "model", "rpd"} <= set(m) for m in cfg))
        for m in cfg:   # reply + prompt headroom must fit inside the tokens-per-minute limit
            if m.get("tpm"): self.assertLess(m["max_out"] + 2500, m["tpm"] + 1)

    def test_failover_moves_on_and_cools_down_broken_provider(self):
        class Broken:
            name = "broken"; calls = 0
            def complete(self, *a, **k): Broken.calls += 1; raise LLMError("HTTP 404")
        f = FailoverLLM([Broken(), MockLLM(["a", "b", "c"])], cooldown=600)
        self.assertEqual(f.complete("x"), "a"); self.assertEqual(f.complete("x"), "b"); self.assertEqual(Broken.calls, 1)   # not retried while cooling down
        g = FailoverLLM([Broken()], cooldown=600)
        with self.assertRaises(LLMError): g.complete("x")


if __name__ == "__main__":
    unittest.main()
