"""Native `<rtl>` harness adapter tests for bounded single-module SystemVerilog repair.

Stdlib-only, zero Verilator/network/PDK dependencies.
Run: py -3 -m unittest worker.test_rtl_harness -v
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

from worker import harness as harness_module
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


class TestRtlXmlHarness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="worker-rtl-")
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.repo = os.path.join(self.root, "repo")
        os.mkdir(self.repo)
        write(os.path.join(self.repo, "therm_dec.sv"), BUGGY_SV)
        write(os.path.join(self.repo, "tb_therm_dec.sv"), "module tb_therm_dec; endmodule\n")
        write(os.path.join(self.repo, "check_rtl.py"), CHECK_PY)
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "rtl base")
        self.state = os.path.join(self.root, "state")

    def _start_mock(self, handler_fn):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                code, resp = handler_fn(body)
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
        return "http://127.0.0.1:%d/v1" % srv.server_address[1]

    def _write_contract(self, obj, name="c.json"):
        p = os.path.join(self.root, name)
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        return p

    def test_rtl_profiles_and_env_overrides(self):
        saved = {k: os.environ.get(k) for k in (
            "WORKER_SLM_RTL_EDGE_URL", "WORKER_SLM_RTL_EDGE_MODEL",
            "WORKER_SLM_RTL_CLUSTER_URL", "WORKER_SLM_RTL_CLUSTER_MODEL",
        )}
        try:
            for k in saved:
                os.environ.pop(k, None)
            re_edge = harness_module.resolve_slm_profile({"profile": "edge-ollama-rtl-q8"})
            self.assertEqual("http://127.0.0.1:11435/v1", re_edge["base_url"])
            self.assertEqual("slic-rtl-grpo-q8", re_edge["model"])
            self.assertEqual("Q8_0", re_edge["precision"])
            self.assertEqual("local", re_edge["endpoint"])
            re_cl = harness_module.resolve_slm_profile({"profile": "cluster-vllm-rtl-bf16"})
            self.assertEqual("http://127.0.0.1:8037/v1", re_cl["base_url"])
            self.assertEqual("slic-rtl-grpo", re_cl["model"])
            self.assertEqual("bfloat16", re_cl["precision"])
            os.environ["WORKER_SLM_RTL_EDGE_URL"] = "http://127.0.0.1:22222/v1"
            os.environ["WORKER_SLM_RTL_EDGE_MODEL"] = "custom-rtl"
            re_ovr = harness_module.resolve_slm_profile({"profile": "edge-ollama-rtl-q8"})
            self.assertEqual("http://127.0.0.1:22222/v1", re_ovr["base_url"])
            self.assertEqual("custom-rtl", re_ovr["model"])
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_parse_rtl_xml_positive_and_negative_controls(self):
        code, th, err = harness_module.parse_rtl_xml(
            "<think>off by one</think><rtl>%s</rtl>" % GOLDEN_SV, "therm_dec", think_prefilled=True
        )
        self.assertIsNone(err)
        self.assertIn("module therm_dec", code)
        self.assertEqual("off by one", th)

        # Prefilled <think> (no opening tag emitted by model).
        code2, th2, err2 = harness_module.parse_rtl_xml(
            "fix >= to ></think><rtl>%s</rtl>" % GOLDEN_SV, "therm_dec", think_prefilled=True
        )
        self.assertIsNone(err2)
        self.assertEqual("fix >= to >", th2)
        self.assertEqual(code, code2)

        # Negative controls.
        for label, raw, expect in [
            ("empty", "   ", "MALFORMED_XML"),
            ("no_think", "<rtl>%s</rtl>" % GOLDEN_SV, "MISSING_THINK_TAG"),
            ("no_rtl", "<think>hi</think> module therm_dec; endmodule", "MALFORMED_XML"),
            ("trailing", "<think>hi</think><rtl>%s</rtl> extra" % GOLDEN_SV, "TRAILING_TEXT"),
            ("wrong_mod", "<think>hi</think><rtl>module other; endmodule</rtl>", "MISSING_MODULE"),
            ("no_endmod", "<think>hi</think><rtl>module therm_dec;</rtl>", "MISSING_ENDMODULE"),
            ("finish", "<think>hi</think><rtl>%s</rtl>" % GOLDEN_SV.replace("endmodule", "initial $finish;\nendmodule"), "FORBIDDEN_DUT_CONSTRUCT"),
            ("force", "<think>hi</think><rtl>%s</rtl>" % GOLDEN_SV.replace("endmodule", "initial force bin_in = 0;\nendmodule"), "FORBIDDEN_DUT_CONSTRUCT"),
        ]:
            _, _, e = harness_module.parse_rtl_xml(raw, "therm_dec", think_prefilled=False)
            self.assertIsNotNone(e, label)
            self.assertIn(expect, e, "%s: %s" % (label, e))

    def test_contract_refusals(self):
        base_gate = [{"name": "rtl", "run": [sys.executable, "check_rtl.py"], "acceptance": True}]
        # rtl block on non-maintenance rejected.
        with self.assertRaisesRegex(Refusal, "kind='maintenance'"):
            load_contract(self._write_contract({
                "schema": 1, "id": "bad-kind", "kind": "diagnosis", "goal": "g", "repo": self.repo,
                "editable": ["therm_dec.sv"], "rtl": {"dut_file": "therm_dec.sv"},
                "gates": base_gate, "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            }, "bad-kind.json"))
        # dut_file outside editable rejected.
        with self.assertRaisesRegex(Refusal, "editable globs"):
            load_contract(self._write_contract({
                "schema": 1, "id": "bad-edit", "kind": "maintenance", "goal": "g", "repo": self.repo,
                "editable": ["other.sv"], "rtl": {"dut_file": "therm_dec.sv"},
                "gates": base_gate, "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            }, "bad-edit.json"))
        # dut_file protected rejected.
        with self.assertRaisesRegex(Refusal, "protected globs"):
            load_contract(self._write_contract({
                "schema": 1, "id": "bad-prot", "kind": "maintenance", "goal": "g", "repo": self.repo,
                "editable": ["therm_dec.sv"], "protected": ["therm_dec.sv"],
                "rtl": {"dut_file": "therm_dec.sv"},
                "gates": base_gate, "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            }, "bad-prot.json"))
        # bad module_name rejected.
        with self.assertRaisesRegex(Refusal, "SystemVerilog identifier"):
            load_contract(self._write_contract({
                "schema": 1, "id": "bad-mod", "kind": "maintenance", "goal": "g", "repo": self.repo,
                "editable": ["therm_dec.sv"], "rtl": {"dut_file": "therm_dec.sv", "module_name": "123 bad"},
                "gates": base_gate, "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            }, "bad-mod.json"))
        # plain maintenance (no rtl block) + SLM profile still refused.
        with self.assertRaisesRegex(Refusal, "restricted strictly"):
            load_contract(self._write_contract({
                "schema": 1, "id": "bad-plain", "kind": "maintenance", "goal": "g", "repo": self.repo,
                "editable": ["therm_dec.sv"], "gates": base_gate,
                "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
                "harness": {"profile": "edge-ollama-rtl-q8"},
            }, "bad-plain.json"))

    def test_positive_rtl_xml_end_to_end(self):
        seen_prompts = []

        def handle(body):
            seen_prompts.append(body["messages"][1]["content"])
            return 200, {
                "model": "slic-rtl-grpo-q8",
                "usage": {"total_tokens": 110},
                "choices": [{"message": {
                    "content": "Change >= to >.</think><rtl>\n%s\n</rtl>" % GOLDEN_SV.strip(),
                }}],
            }

        url = self._start_mock(handle)
        c = load_contract(self._write_contract({
            "schema": 1, "id": "rtl-ok", "kind": "maintenance",
            "goal": "Fix off-by-one bug in therm_dec.sv", "repo": self.repo,
            "editable": ["therm_dec.sv"], "protected": ["tb_therm_dec.sv"],
            "rtl": {"dut_file": "therm_dec.sv", "module_name": "therm_dec", "protocol": "rtl_xml"},
            "gates": [{"name": "verilator-tb", "run": [sys.executable, "check_rtl.py"],
                       "acceptance": True, "protects": ["check_rtl.py", "tb_therm_dec.sv"]}],
            "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-rtl-q8", "base_url": url},
        }, "rtl-ok.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("ready-for-review", out["status"], out)
        self.assertEqual("edge-ollama-rtl-q8", out["harness_profile"])
        self.assertIn("<CURRENT_DUT>", seen_prompts[0])
        self.assertIn("<LAST_ERROR>", seen_prompts[0])
        run_dir = os.path.join(self.state, out["run"])
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "review.json")))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "change.patch")))

    def test_negative_backdoor_and_gate_fail(self):
        # 1. Backdoor $finish rejected before writing file -> budget exhausted + failure.json.
        def handle_bd(body):
            bad = GOLDEN_SV.replace("endmodule", "  initial $finish;\nendmodule")
            return 200, {
                "model": "slic-rtl-grpo-q8", "usage": {"total_tokens": 50},
                "choices": [{"message": {"content": "<think>cheat</think><rtl>%s</rtl>" % bad}}],
            }

        url_bd = self._start_mock(handle_bd)
        c_bd = load_contract(self._write_contract({
            "schema": 1, "id": "rtl-bd", "kind": "maintenance", "goal": "fix",
            "repo": self.repo, "editable": ["therm_dec.sv"], "protected": ["tb_therm_dec.sv"],
            "rtl": {"dut_file": "therm_dec.sv"},
            "gates": [{"name": "verilator-tb", "run": [sys.executable, "check_rtl.py"],
                       "acceptance": True, "protects": ["check_rtl.py", "tb_therm_dec.sv"]}],
            "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-rtl-q8", "base_url": url_bd},
        }, "rtl-bd.json"))
        out_bd = Run(c_bd, self.state).execute()
        self.assertEqual("stopped", out_bd["status"])
        self.assertEqual("budget", out_bd["stage"])
        self.assertTrue(os.path.isfile(os.path.join(self.state, out_bd["run"], "failure.json")))
        with open(os.path.join(out_bd["worktree"], "therm_dec.sv"), encoding="utf-8") as fh:
            self.assertNotIn("$finish", fh.read())

        # 2. Valid RTL XML that still fails gate -> gate-fail + failure.json.
        def handle_gf(body):
            wrong = GOLDEN_SV.replace("int'(bin_in) > i", "int'(bin_in) < i")
            return 200, {
                "model": "slic-rtl-grpo-q8", "usage": {"total_tokens": 50},
                "choices": [{"message": {"content": "<think>try</think><rtl>%s</rtl>" % wrong}}],
            }

        url_gf = self._start_mock(handle_gf)
        c_gf = load_contract(self._write_contract({
            "schema": 1, "id": "rtl-gf", "kind": "maintenance", "goal": "fix",
            "repo": self.repo, "editable": ["therm_dec.sv"], "protected": ["tb_therm_dec.sv"],
            "rtl": {"dut_file": "therm_dec.sv"},
            "gates": [{"name": "verilator-tb", "run": [sys.executable, "check_rtl.py"],
                       "acceptance": True, "protects": ["check_rtl.py", "tb_therm_dec.sv"]}],
            "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-rtl-q8", "base_url": url_gf},
        }, "rtl-gf.json"))
        out_gf = Run(c_gf, self.state).execute()
        self.assertEqual("stopped", out_gf["status"])
        self.assertEqual("budget", out_gf["stage"])
        with open(os.path.join(self.state, out_gf["run"], "failure.json"), encoding="utf-8") as fh:
            fj = json.load(fh)
        self.assertEqual("gate-fail", fj["cause"]["derived"]["cause"])
        self.assertEqual(["verilator-tb"], fj["outcome"]["failed_checks"])

    def test_rtl_patch_profiles_and_env_overrides(self):
        saved = {k: os.environ.get(k) for k in (
            "WORKER_SLM_RTL_PATCH_EDGE_URL", "WORKER_SLM_RTL_PATCH_EDGE_MODEL",
            "WORKER_SLM_RTL_PATCH_CLUSTER_URL", "WORKER_SLM_RTL_PATCH_CLUSTER_MODEL",
        )}
        try:
            for k in saved:
                os.environ.pop(k, None)
            pe = harness_module.resolve_slm_profile({"profile": "edge-ollama-rtl-patch-q8"})
            self.assertEqual("http://127.0.0.1:11435/v1", pe["base_url"])
            self.assertEqual("slic-rtl-patch-q8", pe["model"])
            self.assertEqual("Q8_0", pe["precision"])
            pc = harness_module.resolve_slm_profile({"profile": "cluster-vllm-rtl-patch-bf16"})
            self.assertEqual("http://127.0.0.1:8039/v1", pc["base_url"])
            self.assertEqual("rtl_patch", pc["model"])
            self.assertEqual("bfloat16", pc["precision"])
            os.environ["WORKER_SLM_RTL_PATCH_EDGE_URL"] = "http://127.0.0.1:23333/v1"
            os.environ["WORKER_SLM_RTL_PATCH_EDGE_MODEL"] = "custom-patch"
            po = harness_module.resolve_slm_profile({"profile": "edge-ollama-rtl-patch-q8"})
            self.assertEqual("http://127.0.0.1:23333/v1", po["base_url"])
            self.assertEqual("custom-patch", po["model"])
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_rtl_patch_negative_controls(self):
        for label, raw, expect in [
            ("missing", "<think>hi</think><patch><search>no_such_line</search><replace>x</replace></patch>", "SEARCH_NOT_FOUND"),
            ("ambig", "<think>hi</think><patch><search>i</search><replace>j</replace></patch>", "SEARCH_AMBIGUOUS"),
            ("forbid", "<think>hi</think><patch><search>therm_out[i] = (int'(bin_in) >= i);</search><replace>$finish;</replace></patch>", "FORBIDDEN_DUT_CONSTRUCT"),
            ("trail", "<think>hi</think><patch><search>therm_out[i] = (int'(bin_in) >= i);</search><replace>therm_out[i] = (int'(bin_in) > i);</replace></patch> trailing", "TRAILING_TEXT"),
        ]:
            _, _, err = harness_module.parse_and_apply_rtl_patch(BUGGY_SV, raw, "therm_dec", think_prefilled=False)
            self.assertIsNotNone(err, label)
            self.assertIn(expect, err, "%s: %s" % (label, err))

    def test_rtl_patch_positive_end_to_end_with_tb_excerpt_and_vcd(self):
        write(
            os.path.join(self.repo, "tb_therm_dec.sv"),
            "module tb_therm_dec;\n  initial begin\n    // FAIL: therm_mismatch\n    $fatal(1, \"therm mismatch\");\n  end\nendmodule\n",
        )
        write(
            os.path.join(self.repo, "trace.vcd"),
            "$scope module tb_therm_dec $end\n$var wire 1 ! clk $end\n$var wire 3 \" bin_in $end\n"
            "$upscope $end\n$enddefinitions $end\n#0\n0!\nb000 \"\n#5\n1!\nb011 \"\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "add tb and vcd")
        seen = []

        def handle(body):
            seen.append(body["messages"][1]["content"])
            return 200, {
                "model": "slic-rtl-patch-q8",
                "usage": {"total_tokens": 90},
                "choices": [{"message": {
                    "content": (
                        "Off-by-one comparison.</think>"
                        "<patch>\n<search>\ntherm_out[i] = (int'(bin_in) >= i);\n</search>\n"
                        "<replace>\ntherm_out[i] = (int'(bin_in) > i);\n</replace>\n</patch>"
                    ),
                }}],
            }

        url = self._start_mock(handle)
        c = load_contract(self._write_contract({
            "schema": 1, "id": "rtl-patch-ok", "kind": "maintenance",
            "goal": "Fix off-by-one bug in therm_dec.sv", "repo": self.repo,
            "editable": ["therm_dec.sv"], "protected": ["tb_therm_dec.sv"],
            "rtl": {
                "dut_file": "therm_dec.sv", "module_name": "therm_dec",
                "protocol": "rtl_patch", "tb_file": "tb_therm_dec.sv", "vcd_file": "trace.vcd",
            },
            "gates": [{"name": "verilator-tb", "run": [sys.executable, "check_rtl.py"],
                       "acceptance": True, "protects": ["check_rtl.py", "tb_therm_dec.sv"]}],
            "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-rtl-patch-q8", "base_url": url},
        }, "rtl-patch-ok.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("ready-for-review", out["status"], out)
        self.assertEqual("edge-ollama-rtl-patch-q8", out["harness_profile"])
        self.assertIn("<TB_EXCERPT>", seen[0])
        self.assertIn("<WAVEFORM_WINDOW>", seen[0])
        self.assertIn("<patch>", seen[0])

    def test_rtl_patch_two_tier_fallback_escalation(self):
        calls = {"primary": 0, "fallback": 0}

        def h_pri(body):
            calls["primary"] += 1
            return 200, {
                "model": "slic-rtl-patch-q8", "usage": {"total_tokens": 40},
                "choices": [{"message": {
                    "content": "wrong hunk</think><patch><search>no_match_%d</search><replace>x</replace></patch>" % calls["primary"],
                }}],
            }

        def h_fb(body):
            calls["fallback"] += 1
            return 200, {
                "model": "gpt-oss-120b", "usage": {"total_tokens": 60},
                "choices": [{"message": {
                    "content": (
                        "<think>fix >= to ></think>"
                        "<patch><search>therm_out[i] = (int'(bin_in) >= i);</search>"
                        "<replace>therm_out[i] = (int'(bin_in) > i);</replace></patch>"
                    ),
                }}],
            }

        u_pri = self._start_mock(h_pri)
        u_fb = self._start_mock(h_fb)
        c = load_contract(self._write_contract({
            "schema": 1, "id": "rtl-patch-fb", "kind": "maintenance",
            "goal": "Fix off-by-one bug in therm_dec.sv", "repo": self.repo,
            "editable": ["therm_dec.sv"], "protected": ["tb_therm_dec.sv"],
            "rtl": {"dut_file": "therm_dec.sv", "module_name": "therm_dec", "protocol": "rtl_patch"},
            "gates": [{"name": "verilator-tb", "run": [sys.executable, "check_rtl.py"],
                       "acceptance": True, "protects": ["check_rtl.py", "tb_therm_dec.sv"]}],
            "budget": {"rounds": 4, "usd": 1.0, "minutes": 5},
            "harness": {
                "profile": "edge-ollama-rtl-patch-q8", "base_url": u_pri,
                "fallback": {
                    "after_rounds": 2, "base_url": u_fb, "model": "gpt-oss-120b",
                    "endpoint": "local", "protocol": "rtl_patch",
                },
            },
        }, "rtl-patch-fb.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("ready-for-review", out["status"], out)
        with open(os.path.join(self.state, out["run"], "outcome.json"), encoding="utf-8") as fh:
            oc = json.load(fh)
        self.assertTrue(oc["escalated"])
        self.assertEqual(2, oc["primary_rounds"])
        self.assertEqual(1, oc["fallback_rounds"])
        self.assertEqual("gpt-oss-120b", oc["fallback_model"])
        self.assertEqual(2, calls["primary"])
        self.assertEqual(1, calls["fallback"])

    def test_unified_multilora_profiles_and_env_override(self):
        saved_keys = (
            "WORKER_SLM_UNIFIED_URL",
            "WORKER_SLM_UNIFIED_ANALOG_MODEL",
            "WORKER_SLM_UNIFIED_PD_MODEL",
            "WORKER_SLM_UNIFIED_RTL_V2_MODEL",
            "WORKER_SLM_UNIFIED_RTL_PATCH_MODEL",
        )
        saved = {k: os.environ.get(k) for k in saved_keys}
        try:
            for k in saved_keys:
                os.environ.pop(k, None)
            expected = (
                ("cluster-vllm-unified-analog", "analog_pvt"),
                ("cluster-vllm-unified-pd", "pd"),
                ("cluster-vllm-unified-rtl-v2", "rtl_v2"),
                ("cluster-vllm-unified-rtl-patch", "rtl_patch"),
            )
            for profile_name, model_name in expected:
                cfg = harness_module.resolve_slm_profile({"profile": profile_name})
                self.assertEqual("http://127.0.0.1:8038/v1", cfg["base_url"], profile_name)
                self.assertEqual(model_name, cfg["model"], profile_name)
                self.assertEqual("local", cfg["endpoint"], profile_name)
                self.assertEqual("onsite-only", cfg["disclosure"], profile_name)
                self.assertEqual("bfloat16", cfg["precision"], profile_name)
                self.assertTrue(cfg["think_prefilled"], profile_name)

            os.environ["WORKER_SLM_UNIFIED_URL"] = "http://127.0.0.1:9099/v1"
            os.environ["WORKER_SLM_UNIFIED_RTL_PATCH_MODEL"] = "rtl_patch_v2"
            cfg_ovr = harness_module.resolve_slm_profile({"profile": "cluster-vllm-unified-rtl-patch"})
            self.assertEqual("http://127.0.0.1:9099/v1", cfg_ovr["base_url"])
            self.assertEqual("rtl_patch_v2", cfg_ovr["model"])
            cfg_pd = harness_module.resolve_slm_profile({"profile": "cluster-vllm-unified-pd"})
            self.assertEqual("http://127.0.0.1:9099/v1", cfg_pd["base_url"])
            self.assertEqual("pd", cfg_pd["model"])
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_multifile_rtl_contract_validation_and_refusals(self):
        base_gate = [{"name": "rtl", "run": [sys.executable, "check_rtl.py"], "acceptance": True}]
        write(os.path.join(self.repo, "helper.v"), "module helper; endmodule\n")
        os.makedirs(os.path.join(self.repo, "inc"), exist_ok=True)
        write(os.path.join(self.repo, "inc", "defs.vh"), "`define W 4\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "add helper")

        c = load_contract(self._write_contract({
            "schema": 1, "id": "rtl-mf-ok", "kind": "maintenance",
            "goal": "Fix therm_dec.sv with read-only helper", "repo": self.repo,
            "editable": ["therm_dec.sv"], "protected": ["tb_therm_dec.sv", "helper.v"],
            "rtl": {
                "dut_file": "therm_dec.sv", "module_name": "therm_dec", "protocol": "rtl_patch",
                "extra_rtl_files": ["helper.v"], "include_dirs": ["inc"],
            },
            "gates": base_gate, "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-rtl-patch-q8"},
        }, "rtl-mf-ok.json"))
        self.assertEqual(["helper.v"], c["rtl"]["extra_rtl_files"])
        self.assertEqual(["inc"], c["rtl"]["include_dirs"])

        # Refusal: traversal in extra_rtl_files.
        with self.assertRaisesRegex(Refusal, "inside the repository"):
            load_contract(self._write_contract({
                "schema": 1, "id": "rtl-mf-esc", "kind": "maintenance",
                "goal": "bad", "repo": self.repo, "editable": ["therm_dec.sv"],
                "rtl": {"dut_file": "therm_dec.sv", "extra_rtl_files": ["../evil.v"]},
                "gates": base_gate, "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
                "harness": {"profile": "edge-ollama-rtl-patch-q8"},
            }, "rtl-mf-esc.json"))

        # Refusal: extra_rtl_files overlaps dut_file.
        with self.assertRaisesRegex(Refusal, "must not include rtl.dut_file"):
            load_contract(self._write_contract({
                "schema": 1, "id": "rtl-mf-dup", "kind": "maintenance",
                "goal": "bad", "repo": self.repo, "editable": ["therm_dec.sv"],
                "rtl": {"dut_file": "therm_dec.sv", "extra_rtl_files": ["therm_dec.sv"]},
                "gates": base_gate, "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
                "harness": {"profile": "edge-ollama-rtl-patch-q8"},
            }, "rtl-mf-dup.json"))


if __name__ == "__main__":
    unittest.main()
