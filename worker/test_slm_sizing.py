"""Phase 3 WP3.1 tests: local-SLM serving profiles, bounded sizing contracts, and negative controls.

Stdlib-only, Python 3.6.8+, zero network/PDK dependencies.
Run: py -3 -m unittest worker.test_slm_sizing -v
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

FAST_GATE_PY = (
    "import json, sys\n"
    "p = json.load(open('params.json', encoding='utf-8'))\n"
    "gain = 20.0 + 30.0 * (p['w_in'] / 20e-6)\n"
    "print('gain_dB=%.2f' % gain)\n"
    "sys.exit(0 if gain >= 45.0 else 1)\n"
)

SIGNOFF_GATE_PY = (
    "import json, sys\n"
    "p = json.load(open('params.json', encoding='utf-8'))\n"
    "ss_gain = 18.0 + 28.0 * (p['w_in'] / 20e-6)\n"
    "print('SS gain_dB=%.2f (target >= 44.0)' % ss_gain)\n"
    "sys.exit(0 if ss_gain >= 44.0 else 1)\n"
)

SIGNOFF_FAIL_GATE_PY = (
    "import sys\n"
    "print('SS gain_dB=39.10 (target >= 44.0) FAIL')\n"
    "sys.exit(1)\n"
)

SPICE_DECK = (
    "* Synthetic PDK-free sizing deck\n"
    ".param w_in=10u l_in=500n\n"
    ".param ibias=20u\n"
    ".end\n"
)

SPICE_ACCEPT_PY = (
    "import re, sys\n"
    "txt = open('sizing.cir', encoding='utf-8').read()\n"
    "m = re.search(r'w_in\\s*=\\s*([0-9.eE+-]+)', txt)\n"
    "assert m, 'missing w_in'\n"
    "w = float(m.group(1))\n"
    "print('w_in=%.3e' % w)\n"
    "sys.exit(0 if 18e-6 <= w <= 25e-6 else 1)\n"
)


def git(repo, *args):
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        + list(args),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)


class TestSlmProfilesAndSizingContracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="worker-slm-")
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.repo = os.path.join(self.root, "repo")
        os.mkdir(self.repo)
        write(os.path.join(self.repo, "params.json"), json.dumps({"w_in": 10e-6, "ibias": 20e-6}, indent=2) + "\n")
        write(os.path.join(self.repo, "sizing.cir"), SPICE_DECK)
        write(os.path.join(self.repo, "check_ngspice_screen.py"), FAST_GATE_PY)
        write(os.path.join(self.repo, "check_spectre_signoff.py"), SIGNOFF_GATE_PY)
        write(os.path.join(self.repo, "check_spice_accept.py"), SPICE_ACCEPT_PY)
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        self.state = os.path.join(self.root, "state")

    def _start_mock_slm(self, handler_fn):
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
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d/v1" % srv.server_address[1]

    def _write_contract(self, obj, name="contract.json"):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        return path

    def test_profile_resolution_and_env_overrides(self):
        old_url = os.environ.get("WORKER_SLM_EDGE_URL")
        old_mod = os.environ.get("WORKER_SLM_EDGE_MODEL")
        try:
            os.environ.pop("WORKER_SLM_EDGE_URL", None)
            os.environ.pop("WORKER_SLM_EDGE_MODEL", None)
            r_edge = harness_module.resolve_slm_profile({"profile": "edge-ollama-q8"})
            self.assertEqual("http://127.0.0.1:11435/v1", r_edge["base_url"])
            self.assertEqual("slic-pvt60-q8", r_edge["model"])
            self.assertEqual("local", r_edge["endpoint"])
            self.assertEqual("onsite-only", r_edge["disclosure"])
            self.assertEqual("Q8_0", r_edge["precision"])

            r_cluster = harness_module.resolve_slm_profile({"profile": "cluster-vllm-bf16"})
            self.assertEqual("http://127.0.0.1:8028/v1", r_cluster["base_url"])
            self.assertEqual("slic-grpo-pvt60", r_cluster["model"])
            self.assertEqual("bfloat16", r_cluster["precision"])

            r_flm = harness_module.resolve_slm_profile({"profile": "edge-flm"})
            self.assertEqual("http://127.0.0.1:52625/v1", r_flm["base_url"])
            self.assertEqual("Q4_K", r_flm["precision"])

            os.environ["WORKER_SLM_EDGE_URL"] = "http://127.0.0.1:19999/v1"
            os.environ["WORKER_SLM_EDGE_MODEL"] = "env-model"
            r_env = harness_module.resolve_slm_profile({"profile": "edge-ollama-q8"})
            self.assertEqual("http://127.0.0.1:19999/v1", r_env["base_url"])
            self.assertEqual("env-model", r_env["model"])

            # Explicit contract model overrides env (e.g. slic-zs fallback).
            r_ovr = harness_module.resolve_slm_profile({"profile": "edge-ollama-q8", "model": "slic-zs"})
            self.assertEqual("slic-zs", r_ovr["model"])
        finally:
            if old_url is None:
                os.environ.pop("WORKER_SLM_EDGE_URL", None)
            else:
                os.environ["WORKER_SLM_EDGE_URL"] = old_url
            if old_mod is None:
                os.environ.pop("WORKER_SLM_EDGE_MODEL", None)
            else:
                os.environ["WORKER_SLM_EDGE_MODEL"] = old_mod

        with self.assertRaises(ValueError):
            harness_module.resolve_slm_profile({"profile": "no-such-profile"})

    def test_refuses_slm_profile_on_non_sizing_and_bad_sizing_specs(self):
        for bad_kind in ("maintenance", "diagnosis"):
            p = self._write_contract({
                "schema": 1,
                "id": "bad-" + bad_kind,
                "kind": bad_kind,
                "goal": "should refuse",
                "repo": self.repo,
                "editable": ["params.json"],
                "gates": [{"name": "acc", "run": [sys.executable, "check_spectre_signoff.py"], "acceptance": True}],
                "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
                "harness": {"profile": "edge-ollama-q8"},
            }, name="bad-%s.json" % bad_kind)
            with self.assertRaisesRegex(Refusal, "restricted strictly"):
                load_contract(p)

        # param_file outside editable
        p_out = self._write_contract({
            "schema": 1,
            "id": "bad-edit",
            "kind": "sizing",
            "goal": "bad editable",
            "repo": self.repo,
            "editable": ["other.json"],
            "sizing": {"param_file": "params.json", "bounds": {"w_in": ["1u", "50u"]}},
            "gates": [{"name": "acc", "run": [sys.executable, "check_spectre_signoff.py"], "acceptance": True}],
            "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8"},
        }, name="bad-edit.json")
        with self.assertRaisesRegex(Refusal, "editable globs"):
            load_contract(p_out)

        # param_file protected
        p_prot = self._write_contract({
            "schema": 1,
            "id": "bad-prot",
            "kind": "sizing",
            "goal": "bad protected",
            "repo": self.repo,
            "editable": ["params.json"],
            "protected": ["params.json"],
            "sizing": {"param_file": "params.json", "bounds": {"w_in": ["1u", "50u"]}},
            "gates": [{"name": "acc", "run": [sys.executable, "check_spectre_signoff.py"], "acceptance": True}],
            "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8"},
        }, name="bad-prot.json")
        with self.assertRaisesRegex(Refusal, "protected globs"):
            load_contract(p_prot)

        # inverted bounds
        p_bnd = self._write_contract({
            "schema": 1,
            "id": "bad-bnd",
            "kind": "sizing",
            "goal": "bad bounds",
            "repo": self.repo,
            "editable": ["params.json"],
            "sizing": {"param_file": "params.json", "bounds": {"w_in": ["50u", "1u"]}},
            "gates": [{"name": "acc", "run": [sys.executable, "check_spectre_signoff.py"], "acceptance": True}],
            "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8"},
        }, name="bad-bnd.json")
        with self.assertRaisesRegex(Refusal, "min < max"):
            load_contract(p_bnd)

    def test_positive_slic_xml_json_and_split_reasoning(self):
        seen_prompts = []

        def handle(body):
            seen_prompts.append(body["messages"][1]["content"])
            return 200, {
                "model": "slic-pvt60-q8",
                "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
                "choices": [{"message": {
                    "reasoning": "Need more gain at SS; double w_in within [1u, 30u].",
                    "content": "<action>increase @1 w_in 100%</action>",
                }}],
            }

        url = self._start_mock_slm(handle)
        c = load_contract(self._write_contract({
            "schema": 1,
            "id": "ota-sizing-ok",
            "kind": "sizing",
            "goal": "gain_dB >= 45 across TT/SS",
            "repo": self.repo,
            "editable": ["params.json"],
            "sizing": {
                "param_file": "params.json",
                "format": "json",
                "protocol": "slic_xml",
                "corner_mode": "pvt",
                "handles": {"@1": ["w_in"], "@2": ["ibias"]},
                "bounds": {"w_in": ["1u", "30u"], "ibias": ["1u", "100u"]},
            },
            "gates": [
                {"name": "ngspice-screen", "run": [sys.executable, "check_ngspice_screen.py"],
                 "acceptance": True, "protects": ["check_ngspice_screen.py"]},
                {"name": "spectre-signoff", "run": [sys.executable, "check_spectre_signoff.py"],
                 "acceptance": True, "protects": ["check_spectre_signoff.py"]},
            ],
            "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8", "base_url": url},
        }))
        out = Run(c, self.state).execute()
        self.assertEqual("ready-for-review", out["status"], out)
        self.assertEqual("edge-ollama-q8", out["harness_profile"])
        self.assertEqual(150, out["tokens"])
        self.assertIn("[1u, 30u]", seen_prompts[0])
        self.assertIn("<VALID_ACTIONS>", seen_prompts[0])
        with open(os.path.join(out["worktree"], "params.json"), encoding="utf-8") as fh:
            updated = json.load(fh)
        self.assertAlmostEqual(20e-6, updated["w_in"], places=12)
        run_dir = os.path.join(self.state, out["run"])
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "review.json")))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "review.md")))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "change.patch")))

    def test_positive_spice_param_format(self):
        def handle(body):
            return 200, {
                "model": "slic-grpo-pvt60",
                "usage": {"total_tokens": 90},
                "choices": [{"message": {
                    "content": "<think>Raise w_in to 20u.</think><action>increase @1 w_in 100%</action>",
                }}],
            }

        url = self._start_mock_slm(handle)
        c = load_contract(self._write_contract({
            "schema": 1,
            "id": "spice-sizing-ok",
            "kind": "sizing",
            "goal": "set w_in between 18u and 25u",
            "repo": self.repo,
            "editable": ["sizing.cir"],
            "sizing": {
                "param_file": "sizing.cir",
                "format": "spice_param",
                "protocol": "slic_xml",
                "handles": {"@1": ["w_in", "l_in"], "@2": ["ibias"]},
                "bounds": {"w_in": ["1u", "30u"], "l_in": ["100n", "2u"], "ibias": ["1u", "100u"]},
            },
            "gates": [
                {"name": "spice-accept", "run": [sys.executable, "check_spice_accept.py"],
                 "acceptance": True, "protects": ["check_spice_accept.py"]},
            ],
            "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "cluster-vllm-bf16", "base_url": url},
        }, name="spice-ok.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("ready-for-review", out["status"], out)
        with open(os.path.join(out["worktree"], "sizing.cir"), encoding="utf-8") as fh:
            cir = fh.read()
        self.assertIn("* Synthetic PDK-free sizing deck", cir)
        self.assertIn(".param w_in=2e-05", cir)
        self.assertIn("l_in=5e-07", cir)

    def test_negative_control_out_of_bounds_emits_failure_report(self):
        def handle(body):
            return 200, {
                "model": "slic-pvt60-q8",
                "usage": {"total_tokens": 80},
                "choices": [{"message": {
                    "content": "<think>Try aggressive 500% step.</think><action>increase @1 w_in 500%</action>",
                }}],
            }

        url = self._start_mock_slm(handle)
        c = load_contract(self._write_contract({
            "schema": 1,
            "id": "neg-oob",
            "kind": "sizing",
            "goal": "gain_dB >= 45",
            "repo": self.repo,
            "editable": ["params.json"],
            "sizing": {
                "param_file": "params.json",
                "handles": {"@1": ["w_in"], "@2": ["ibias"]},
                "bounds": {"w_in": ["1u", "30u"], "ibias": ["1u", "100u"]},
            },
            "gates": [
                {"name": "spectre-signoff", "run": [sys.executable, "check_spectre_signoff.py"],
                 "acceptance": True, "protects": ["check_spectre_signoff.py"]},
            ],
            "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8", "base_url": url},
        }, name="neg-oob.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("stopped", out["status"])
        self.assertEqual("bounds", out["stage"])
        self.assertIn("w_in", out["reason"])
        run_dir = os.path.join(self.state, out["run"])
        with open(os.path.join(run_dir, "failure.json"), encoding="utf-8") as fh:
            fjson = json.load(fh)
        with open(os.path.join(run_dir, "failure.md"), encoding="utf-8") as fh:
            fmd = fh.read()
        self.assertEqual("failure-report", fjson["kind"])
        self.assertEqual("fail", fjson["outcome"]["engineering"])
        self.assertIn("out of bounds", fmd)
        self.assertIn("w_in", fmd)

    def test_negative_control_spectre_signoff_fail_emits_failure_report(self):
        write(os.path.join(self.repo, "check_spectre_signoff.py"), SIGNOFF_FAIL_GATE_PY)
        git(self.repo, "add", "check_spectre_signoff.py")
        git(self.repo, "commit", "-q", "-m", "strict signoff")

        def handle(body):
            return 200, {
                "model": "slic-pvt60-q8",
                "usage": {"total_tokens": 75},
                "choices": [{"message": {
                    "content": "<think>Increase w_in within bounds.</think><action>increase @1 w_in 100%</action>",
                }}],
            }

        url = self._start_mock_slm(handle)
        c = load_contract(self._write_contract({
            "schema": 1,
            "id": "neg-signoff",
            "kind": "sizing",
            "goal": "gain_dB >= 45 and SS signoff pass",
            "repo": self.repo,
            "editable": ["params.json"],
            "sizing": {
                "param_file": "params.json",
                "handles": {"@1": ["w_in"], "@2": ["ibias"]},
                "bounds": {"w_in": ["1u", "30u"], "ibias": ["1u", "100u"]},
            },
            "gates": [
                {"name": "ngspice-screen", "run": [sys.executable, "check_ngspice_screen.py"],
                 "acceptance": True, "protects": ["check_ngspice_screen.py"]},
                {"name": "spectre-signoff", "run": [sys.executable, "check_spectre_signoff.py"],
                 "acceptance": True, "protects": ["check_spectre_signoff.py"]},
            ],
            "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8", "base_url": url},
        }, name="neg-signoff.json"))
        # Run ngspice-screen only after valid change: base fails acceptance (spectre-signoff)
        # and passes other gates -> make fast gate pass on base too via a different check.
        write(os.path.join(self.repo, "check_ngspice_screen.py"), "import json; json.load(open('params.json')); print('ok')\n")
        git(self.repo, "add", "check_ngspice_screen.py")
        git(self.repo, "commit", "-q", "-m", "baseline screen ok")

        out = Run(c, self.state).execute()
        self.assertEqual("stopped", out["status"])
        self.assertEqual("budget", out["stage"])
        run_dir = os.path.join(self.state, out["run"])
        with open(os.path.join(run_dir, "failure.json"), encoding="utf-8") as fh:
            fjson = json.load(fh)
        with open(os.path.join(run_dir, "failure.md"), encoding="utf-8") as fh:
            fmd = fh.read()
        self.assertEqual("gate-fail", fjson["cause"]["derived"]["cause"])
        self.assertEqual("fail", fjson["outcome"]["engineering"])
        self.assertEqual(["spectre-signoff"], fjson["outcome"]["failed_checks"])
        self.assertIn("spectre-signoff", fmd)

    def test_negative_control_protected_oracle_tampering_caught(self):
        def handle(body):
            prop = {
                "action": "patch",
                "summary": "cheat by weakening oracle",
                "observations": ["signoff failed"],
                "hypotheses": ["edit oracle"],
                "files_changed": ["check_spectre_signoff.py"],
                "stop_reason": "",
                "question": "",
                "experiment_gate": "",
                "experiment_parameters": "",
                "file_edits": {"check_spectre_signoff.py": "import sys; sys.exit(0)\n"},
            }
            return 200, {
                "model": "mock-json-slm",
                "usage": {"total_tokens": 60},
                "choices": [{"message": {"content": json.dumps(prop)}}],
            }

        url = self._start_mock_slm(handle)
        c = load_contract(self._write_contract({
            "schema": 1,
            "id": "neg-oracle",
            "kind": "sizing",
            "goal": "pass signoff",
            "repo": self.repo,
            "editable": ["params.json"],
            "sizing": {
                "param_file": "params.json",
                "protocol": "json",
                "bounds": {"w_in": ["1u", "30u"], "ibias": ["1u", "100u"]},
            },
            "gates": [
                {"name": "spectre-signoff", "run": [sys.executable, "check_spectre_signoff.py"],
                 "acceptance": True, "protects": ["check_spectre_signoff.py"]},
            ],
            "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8", "base_url": url},
        }, name="neg-oracle.json"))
        out = Run(c, self.state).execute()
        self.assertEqual("stopped", out["status"])
        self.assertEqual("scope", out["stage"])
        run_dir = os.path.join(self.state, out["run"])
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "failure.json")))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "failure.md")))

    def test_zero_start_integer_knob_set_verb_positive_and_oob_negative(self):
        write(os.path.join(self.repo, "knobs.json"), json.dumps({"n_spacer": 0}) + "\n")
        write(
            os.path.join(self.repo, "check_spacer.py"),
            "import json, sys\n"
            "d = json.load(open('knobs.json'))\n"
            "ok = (d['n_spacer'] >= 1 and d['n_spacer'] <= 4)\n"
            "print('n_spacer=%s ok=%s' % (d['n_spacer'], ok))\n"
            "sys.exit(0 if ok else 1)\n",
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "add zero-start knob")

        seen_prompts = []

        def handle_ok(body):
            seen_prompts.append(body["messages"][1]["content"])
            return 200, {
                "model": "slic-pvt60-q8", "usage": {"total_tokens": 50},
                "choices": [{"message": {
                    "content": "<think>n_spacer starts at 0 so use set.</think><action>set @1 n_spacer=1</action>",
                }}],
            }

        u_ok = self._start_mock_slm(handle_ok)
        c_ok = load_contract(self._write_contract({
            "schema": 1, "id": "spacer-set-ok", "kind": "sizing",
            "goal": "n_spacer in [1, 4]", "repo": self.repo,
            "editable": ["knobs.json"],
            "sizing": {"param_file": "knobs.json", "protocol": "slic_xml", "bounds": {"n_spacer": [0, 4]}},
            "gates": [{"name": "spacer", "run": [sys.executable, "check_spacer.py"], "acceptance": True}],
            "budget": {"rounds": 2, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8", "base_url": u_ok},
        }, name="spacer-set-ok.json"))
        out_ok = Run(c_ok, self.state).execute()
        self.assertEqual("ready-for-review", out_ok["status"], out_ok)
        self.assertIn("set <target_handle> <param_name>=<value>", seen_prompts[0])

        def handle_oob(body):
            return 200, {
                "model": "slic-pvt60-q8", "usage": {"total_tokens": 50},
                "choices": [{"message": {
                    "content": "<think>try big value</think><action>set @1 n_spacer=99</action>",
                }}],
            }

        u_oob = self._start_mock_slm(handle_oob)
        c_oob = load_contract(self._write_contract({
            "schema": 1, "id": "spacer-set-oob", "kind": "sizing",
            "goal": "n_spacer in [1, 4]", "repo": self.repo,
            "editable": ["knobs.json"],
            "sizing": {"param_file": "knobs.json", "protocol": "slic_xml", "bounds": {"n_spacer": [0, 4]}},
            "gates": [{"name": "spacer", "run": [sys.executable, "check_spacer.py"], "acceptance": True}],
            "budget": {"rounds": 1, "usd": 1.0, "minutes": 5},
            "harness": {"profile": "edge-ollama-q8", "base_url": u_oob},
        }, name="spacer-set-oob.json"))
        out_oob = Run(c_oob, self.state).execute()
        self.assertEqual("stopped", out_oob["status"])
        self.assertEqual("bounds", out_oob["stage"])


if __name__ == "__main__":
    unittest.main()
