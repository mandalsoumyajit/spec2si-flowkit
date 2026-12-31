"""WP5.2 tests: local-first 2-tier hybrid escalation (`harness.fallback`).

Stdlib-only, zero network/PDK/Verilator dependencies.
Run: py -3 -m unittest worker.test_hybrid_escalation -v
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

from worker.controller import Refusal, Run, load_contract

BUGGY_SV = """module therm_dec (
  input  logic [2:0] bin_in,
  output logic [6:0] therm_out
);
  always_comb begin
    for (int i = 0; i < 7; i++) begin
      therm_out[i] = (int'(bin_in) >= i);
    end
  end
endmodule
"""

GOLDEN_SV = BUGGY_SV.replace(">=", ">")
WRONG_SV = BUGGY_SV.replace(">=", "<")

CHECK_PY = (
    "import pathlib, sys\n"
    "txt = pathlib.Path('therm_dec.sv').read_text(encoding='utf-8')\n"
    "ok = ('int\\'(bin_in) > i' in txt) and ('$finish' not in txt)\n"
    "print('therm_ok=%s' % ok)\n"
    "sys.exit(0 if ok else 1)\n"
)


def git(repo, *args):
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        + list(args),
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


class TestHybridEscalation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="worker-esc-")
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.repo = os.path.join(self.root, "repo")
        os.mkdir(self.repo)
        write(os.path.join(self.repo, "therm_dec.sv"), BUGGY_SV)
        write(os.path.join(self.repo, "tb_therm_dec.sv"), "module tb_therm_dec; endmodule\n")
        write(os.path.join(self.repo, "check_rtl.py"), CHECK_PY)
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        self.state = os.path.join(self.root, "state")

    def _start_mock(self, handler_fn):
        calls = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                calls.append(body)
                code, resp = handler_fn(body, len(calls))
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, fmt, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d/v1" % srv.server_address[1], calls

    def _write_contract(self, obj, name="c.json"):
        p = os.path.join(self.root, name)
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        return p

    def _base_contract(self, primary_url, fb_obj, rounds=3):
        return {
            "schema": 1, "id": "esc-test", "kind": "maintenance",
            "goal": "Fix therm_dec.sv", "repo": self.repo,
            "editable": ["therm_dec.sv"], "protected": ["tb_therm_dec.sv"],
            "rtl": {"dut_file": "therm_dec.sv", "module_name": "therm_dec", "protocol": "rtl_xml"},
            "gates": [{"name": "verilator-tb", "run": [sys.executable, "check_rtl.py"],
                       "acceptance": True, "protects": ["check_rtl.py", "tb_therm_dec.sv"]}],
            "budget": {"rounds": rounds, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-rtl-q8", "base_url": primary_url, "fallback": fb_obj},
        }

    def test_contract_validation_refusals(self):
        # after_rounds >= budget.rounds
        with self.assertRaisesRegex(Refusal, "after_rounds"):
            load_contract(self._write_contract(self._base_contract(
                "http://127.0.0.1:11435/v1",
                {"after_rounds": 3, "base_url": "http://127.0.0.1:19999/v1", "model": "gpt-oss-120b"},
                rounds=3,
            ), "bad-after.json"))
        # missing model
        with self.assertRaisesRegex(Refusal, "non-empty model"):
            load_contract(self._write_contract(self._base_contract(
                "http://127.0.0.1:11435/v1",
                {"after_rounds": 1, "base_url": "http://127.0.0.1:19999/v1"},
                rounds=3,
            ), "bad-model.json"))
        # invalid endpoint
        with self.assertRaisesRegex(Refusal, "endpoint"):
            load_contract(self._write_contract(self._base_contract(
                "http://127.0.0.1:11435/v1",
                {"after_rounds": 1, "base_url": "http://127.0.0.1:19999/v1", "model": "m", "endpoint": "public-cloud"},
                rounds=3,
            ), "bad-ep.json"))

    def test_primary_solves_without_escalating(self):
        p_url, p_calls = self._start_mock(lambda body, n: (200, {
            "model": "slic-rtl-grpo-v2-q8", "usage": {"total_tokens": 50},
            "choices": [{"message": {"content": "<think>fix</think><rtl>%s</rtl>" % GOLDEN_SV}}],
        }))
        f_url, f_calls = self._start_mock(lambda body, n: (500, {}))
        c = load_contract(self._write_contract(self._base_contract(
            p_url, {"after_rounds": 2, "base_url": f_url, "model": "gpt-oss-120b", "endpoint": "local"}, rounds=4
        ), "ok-primary.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("ready-for-review", out["status"])
        self.assertEqual(1, len(p_calls))
        self.assertEqual(0, len(f_calls))
        with open(os.path.join(self.state, out["run"], "outcome.json"), encoding="utf-8") as fh:
            oc = json.load(fh)
        self.assertFalse(oc["escalated"])
        self.assertEqual(1, oc["primary_rounds"])
        self.assertEqual(0, oc["fallback_rounds"])

    def test_escalates_after_primary_fails_and_fallback_solves(self):
        p_url, p_calls = self._start_mock(lambda body, n: (200, {
            "model": "slic-rtl-grpo-v2-q8", "usage": {"total_tokens": 40},
            "choices": [{"message": {"content": "<think>bad</think><rtl>%s</rtl>" % WRONG_SV}}],
        }))
        f_url, f_calls = self._start_mock(lambda body, n: (200, {
            "model": "gpt-oss-120b", "usage": {"total_tokens": 60},
            "choices": [{"message": {"content": "<think>fixed</think><rtl>%s</rtl>" % GOLDEN_SV}}],
        }))
        c = load_contract(self._write_contract(self._base_contract(
            p_url, {"after_rounds": 2, "base_url": f_url, "model": "gpt-oss-120b", "endpoint": "local"}, rounds=4
        ), "ok-escalate.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("ready-for-review", out["status"])
        self.assertEqual(2, len(p_calls))
        self.assertEqual(1, len(f_calls))
        with open(os.path.join(self.state, out["run"], "outcome.json"), encoding="utf-8") as fh:
            oc = json.load(fh)
        self.assertTrue(oc["escalated"])
        self.assertEqual(2, oc["primary_rounds"])
        self.assertEqual(1, oc["fallback_rounds"])
        self.assertEqual("gpt-oss-120b", oc["fallback_model"])

    def test_both_fail_writes_failure_report(self):
        p_url, p_calls = self._start_mock(lambda body, n: (200, {
            "model": "local", "usage": {"total_tokens": 20},
            "choices": [{"message": {"content": "<think>w</think><rtl>%s</rtl>" % WRONG_SV}}],
        }))
        f_url, f_calls = self._start_mock(lambda body, n: (200, {
            "model": "fb", "usage": {"total_tokens": 20},
            "choices": [{"message": {"content": "<think>w</think><rtl>%s</rtl>" % WRONG_SV}}],
        }))
        c = load_contract(self._write_contract(self._base_contract(
            p_url, {"after_rounds": 1, "base_url": f_url, "model": "fb", "endpoint": "local"}, rounds=2
        ), "both-fail.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("stopped", out["status"])
        self.assertEqual("budget", out["stage"])
        self.assertEqual(1, len(p_calls))
        self.assertEqual(1, len(f_calls))
        self.assertTrue(os.path.isfile(os.path.join(self.state, out["run"], "failure.json")))
        self.assertTrue(os.path.isfile(os.path.join(self.state, out["run"], "failure.md")))


if __name__ == "__main__":
    unittest.main()
