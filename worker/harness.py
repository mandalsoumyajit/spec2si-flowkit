"""Headless worker harnesses: Claude Code, Codex, Gemini CLI, or OpenAI-compatible HTTP.

A round gets the prompt, runs in the worker's checkout and must end with a
structured proposal matching PROPOSAL. External HTTP harnesses (`openai-compat`,
covering BNL BRAIN and local `flm` servers) receive bounded editable file
snapshots and return `file_edits` validated to remain strictly inside `cwd`.
"""
import glob
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

#: Named local-SLM serving profiles (strictly for bounded `kind: "sizing"` contracts).
SLM_PROFILES = {
    "edge-ollama-q8": {
        "base_url_env": "WORKER_SLM_EDGE_URL",
        "default_base_url": "http://127.0.0.1:11435/v1",
        "model_env": "WORKER_SLM_EDGE_MODEL",
        "default_model": "slic-pvt60-q8",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "Q8_0",
        "think_prefilled": True,
    },
    "cluster-vllm-bf16": {
        "base_url_env": "WORKER_SLM_CLUSTER_URL",
        "default_base_url": "http://127.0.0.1:8028/v1",
        "model_env": "WORKER_SLM_CLUSTER_MODEL",
        "default_model": "slic-grpo-pvt60",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "bfloat16",
        "think_prefilled": True,
    },
    "edge-flm": {
        "base_url_env": "WORKER_SLM_FLM_URL",
        "default_base_url": "http://127.0.0.1:52625/v1",
        "model_env": "WORKER_SLM_FLM_MODEL",
        "default_model": "qwen3.5:4b",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "Q4_K",
        "think_prefilled": True,
    },
    "edge-ollama-rtl-q8": {
        "base_url_env": "WORKER_SLM_RTL_EDGE_URL",
        "default_base_url": "http://127.0.0.1:11435/v1",
        "model_env": "WORKER_SLM_RTL_EDGE_MODEL",
        "default_model": "slic-rtl-grpo-q8",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "Q8_0",
        "think_prefilled": True,
    },
    "cluster-vllm-rtl-bf16": {
        "base_url_env": "WORKER_SLM_RTL_CLUSTER_URL",
        "default_base_url": "http://127.0.0.1:8037/v1",
        "model_env": "WORKER_SLM_RTL_CLUSTER_MODEL",
        "default_model": "slic-rtl-grpo",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "bfloat16",
        "think_prefilled": True,
    },
    "edge-ollama-rtl-patch-q8": {
        "base_url_env": "WORKER_SLM_RTL_PATCH_EDGE_URL",
        "default_base_url": "http://127.0.0.1:11435/v1",
        "model_env": "WORKER_SLM_RTL_PATCH_EDGE_MODEL",
        "default_model": "slic-rtl-patch-q8",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "Q8_0",
        "think_prefilled": True,
    },
    "cluster-vllm-rtl-patch-bf16": {
        "base_url_env": "WORKER_SLM_RTL_PATCH_CLUSTER_URL",
        "default_base_url": "http://127.0.0.1:8039/v1",
        "model_env": "WORKER_SLM_RTL_PATCH_CLUSTER_MODEL",
        "default_model": "rtl_patch",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "bfloat16",
        "think_prefilled": True,
    },
    "cluster-vllm-unified-analog": {
        "base_url_env": "WORKER_SLM_UNIFIED_URL",
        "default_base_url": "http://127.0.0.1:8038/v1",
        "model_env": "WORKER_SLM_UNIFIED_ANALOG_MODEL",
        "default_model": "analog_pvt",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "bfloat16",
        "think_prefilled": True,
    },
    "cluster-vllm-unified-pd": {
        "base_url_env": "WORKER_SLM_UNIFIED_URL",
        "default_base_url": "http://127.0.0.1:8038/v1",
        "model_env": "WORKER_SLM_UNIFIED_PD_MODEL",
        "default_model": "pd",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "bfloat16",
        "think_prefilled": True,
    },
    "cluster-vllm-unified-rtl-v2": {
        "base_url_env": "WORKER_SLM_UNIFIED_URL",
        "default_base_url": "http://127.0.0.1:8038/v1",
        "model_env": "WORKER_SLM_UNIFIED_RTL_V2_MODEL",
        "default_model": "rtl_v2",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "bfloat16",
        "think_prefilled": True,
    },
    "cluster-vllm-unified-rtl-patch": {
        "base_url_env": "WORKER_SLM_UNIFIED_URL",
        "default_base_url": "http://127.0.0.1:8038/v1",
        "model_env": "WORKER_SLM_UNIFIED_RTL_PATCH_MODEL",
        "default_model": "rtl_patch",
        "endpoint": "local",
        "disclosure": "onsite-only",
        "precision": "bfloat16",
        "think_prefilled": True,
    },
}

_ENG_SUFFIXES = (
    ("meg", 1e6),
    ("f", 1e-15),
    ("p", 1e-12),
    ("n", 1e-9),
    ("u", 1e-6),
    ("m", 1e-3),
    ("k", 1e3),
    ("g", 1e9),
    ("t", 1e12),
)
_ENG_NUM_RE = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[fpnumkgt])?$", re.I)
_THINK_RE = re.compile(r"<think>(.*?)</think>", re.S | re.I)
_ACTION_RE = re.compile(r"<action>(.*?)</action>", re.S | re.I)
_RTL_RE = re.compile(r"<rtl>(.*?)</rtl>", re.S | re.I)
_PATCH_RE = re.compile(r"<patch>(.*?)</patch>", re.S | re.I)
_SEARCH_RE = re.compile(r"<search>(.*?)</search>", re.S | re.I)
_REPLACE_RE = re.compile(r"<replace>(.*?)</replace>", re.S | re.I)
_FORBIDDEN_DUT_RE = re.compile(r"\$(?:finish|stop|fatal|exit)\b|\bforce\b|\brelease\b", re.I)
_ACT_PCT_RE = re.compile(
    r"^\s*(increase|decrease)\s+(?:(@\d+)\s+)?([A-Za-z][A-Za-z0-9_]*)\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+))%\s*$",
    re.I,
)
_ACT_SET_RE = re.compile(
    r"^\s*set\s+(?:(@\d+)\s+)?([A-Za-z][A-Za-z0-9_]*)\s*=\s*(\S+)\s*$",
    re.I,
)
_SPICE_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\s]+)")


def resolve_slm_profile(harness_cfg):
    """Merge named SLM_PROFILES defaults -> env vars -> explicit contract fields."""
    cfg = dict(harness_cfg or {})
    pname = cfg.get("profile")
    if pname is None:
        return cfg
    if pname not in SLM_PROFILES:
        raise ValueError("unknown local-SLM profile %r (expected one of %s)"
                         % (pname, ", ".join(sorted(SLM_PROFILES))))
    spec = SLM_PROFILES[pname]
    if not (cfg.get("base_url") or "").strip():
        cfg["base_url"] = os.environ.get(spec["base_url_env"], "").strip() or spec["default_base_url"]
    if not (cfg.get("model") or "").strip():
        cfg["model"] = os.environ.get(spec["model_env"], "").strip() or spec["default_model"]
    cfg.setdefault("endpoint", spec["endpoint"])
    cfg.setdefault("disclosure", spec["disclosure"])
    cfg.setdefault("think_prefilled", spec["think_prefilled"])
    cfg.setdefault("precision", spec["precision"])
    return cfg


def parse_eng_number(raw):
    """Parse a float or SPICE engineering-suffix string (f, p, n, u, m, k, meg, g, t)."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError("non-finite number: %r" % (raw,))
        return val
    if not isinstance(raw, str):
        raise ValueError("expected numeric string, got %r" % (raw,))
    m = _ENG_NUM_RE.match(raw.strip())
    if not m:
        raise ValueError("cannot parse engineering number %r" % (raw,))
    base = float(m.group(1))
    sfx = (m.group(2) or "").lower()
    scale = 1.0
    if sfx:
        for name, mult in _ENG_SUFFIXES:
            if sfx == name:
                scale = mult
                break
    val = base * scale
    if not math.isfinite(val):
        raise ValueError("non-finite engineering number %r" % (raw,))
    return val


def format_eng_number(val):
    """Format a float compactly with SPICE engineering suffixes."""
    val = float(val)
    if val == 0.0:
        return "0"
    av = abs(val)
    for mult, sfx in ((1e9, "G"), (1e6, "Meg"), (1e3, "k"), (1.0, ""),
                      (1e-3, "m"), (1e-6, "u"), (1e-9, "n"), (1e-12, "p"), (1e-15, "f")):
        if av >= mult * 0.999999:
            return "%.6g%s" % (val / mult, sfx)
    return "%.6e" % val


def _safe_rel_path(cwd, rel):
    """Validate rel stays strictly inside cwd; return (norm_rel, abs_target, error_or_None)."""
    if not isinstance(rel, str) or not rel.strip():
        return None, None, "unsafe path: empty path"
    if rel.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", rel):
        return None, None, "unsafe path (absolute): %r" % (rel,)
    norm = rel.replace("\\", "/")
    parts = norm.split("/")
    if ".." in parts or "." in parts or "" in parts:
        return None, None, "unsafe path (traversal/non-normalized): %r" % (rel,)
    real_root = os.path.realpath(cwd)
    target = os.path.realpath(os.path.join(real_root, *parts))
    if not (target == real_root or target.startswith(real_root + os.sep)):
        return None, None, "unsafe path (escapes cwd): %r" % (rel,)
    return norm, target, None


def read_sizing_params(cwd, param_file, fmt="json"):
    """Read bounded sizing parameters from json or spice_param file strictly inside cwd."""
    _, target, err = _safe_rel_path(cwd, param_file)
    if err:
        raise ValueError(err)
    with open(target, "r", encoding="utf-8") as fh:
        text = fh.read()
    if fmt == "json":
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("sizing json param_file must contain a JSON object")
        out = {}
        for k, v in data.items():
            out[str(k)] = parse_eng_number(v)
        return out
    if fmt == "spice_param":
        out = {}
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("*"):
                continue
            if s.lower().startswith(".param "):
                body = s[7:].split("*")[0]
                for m in _SPICE_ASSIGN_RE.finditer(body):
                    out[m.group(1)] = parse_eng_number(m.group(2))
        return out
    raise ValueError("unsupported sizing format %r" % (fmt,))


def write_sizing_params(cwd, param_file, fmt, params):
    """Write updated sizing parameters back to param_file strictly inside cwd."""
    norm, target, err = _safe_rel_path(cwd, param_file)
    if err:
        return None, err
    if fmt == "json":
        ordered = {k: float(params[k]) for k in sorted(params)}
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(ordered, indent=2) + "\n")
        return norm, None
    if fmt == "spice_param":
        with open(target, "r", encoding="utf-8") as fh:
            orig_lines = fh.read().splitlines()
        new_lines = []
        updated_keys = set()
        for line in orig_lines:
            stripped = line.lstrip()
            if stripped.lower().startswith(".param ") and not stripped.startswith("*"):
                def _repl(m):
                    k = m.group(1)
                    if k in params:
                        updated_keys.add(k)
                        return "%s=%.9g" % (k, float(params[k]))
                    return m.group(0)
                new_lines.append(_SPICE_ASSIGN_RE.sub(_repl, line))
            else:
                new_lines.append(line)
        for k in sorted(params):
            if k not in updated_keys:
                new_lines.append(".param %s=%.9g" % (k, float(params[k])))
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(new_lines) + "\n")
        return norm, None
    return None, "unsupported sizing format %r" % (fmt,)


def parse_slic_actions(raw_text, current_params, handles=None):
    """Parse SLIC `<action>` edits without clamping (controller enforces bounds).

    Returns `(proposed_params, applied_descriptions, think_text, error_or_None)`.
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        return dict(current_params), [], "", "empty response from SLM"
    think_m = _THINK_RE.search(raw_text)
    if think_m:
        think_text = think_m.group(1).strip()
    elif "</think>" in raw_text.lower():
        think_text = re.split(r"</think>", raw_text, maxsplit=1, flags=re.I)[0].strip()
    else:
        think_text = ""
    actions = [a.strip() for a in _ACTION_RE.findall(raw_text) if a.strip()]
    if not actions:
        return dict(current_params), [], think_text, "no <action>...</action> block found in SLM output"
    proposed = dict(current_params)
    applied = []
    seen_params = set()
    for act in actions:
        m_pct = _ACT_PCT_RE.match(act)
        m_set = _ACT_SET_RE.match(act) if not m_pct else None
        if m_pct:
            direction, handle, pname, pct_s = m_pct.group(1).lower(), m_pct.group(2), m_pct.group(3), m_pct.group(4)
            pct = float(pct_s)
            if not (0.0 < pct <= 500.0):
                return dict(current_params), [], think_text, "percentage out of range (0, 500]: %r" % (act,)
            if handles is not None and handle is not None:
                allowed = handles.get(handle)
                if allowed is None or pname not in allowed:
                    return dict(current_params), [], think_text, "inadmissible handle/param in action: %r" % (act,)
            if pname not in proposed:
                return dict(current_params), [], think_text, "unknown parameter %r in action: %r" % (pname, act)
            if pname in seen_params:
                return dict(current_params), [], think_text, "duplicate parameter %r in same turn" % (pname,)
            old_v = float(proposed[pname])
            factor = (1.0 + pct / 100.0) if direction == "increase" else (1.0 - pct / 100.0)
            new_v = old_v * factor
            proposed[pname] = new_v
            seen_params.add(pname)
            applied.append("%s %s %s %.4g%% (%.4g -> %.4g)" % (direction, handle or "", pname, pct, old_v, new_v))
        elif m_set:
            handle, pname, val_s = m_set.group(1), m_set.group(2), m_set.group(3)
            if handles is not None and handle is not None:
                allowed = handles.get(handle)
                if allowed is None or pname not in allowed:
                    return dict(current_params), [], think_text, "inadmissible handle/param in action: %r" % (act,)
            try:
                new_v = parse_eng_number(val_s)
            except ValueError as exc:
                return dict(current_params), [], think_text, str(exc)
            if pname in seen_params:
                return dict(current_params), [], think_text, "duplicate parameter %r in same turn" % (pname,)
            old_v = proposed.get(pname)
            proposed[pname] = new_v
            seen_params.add(pname)
            applied.append("set %s %s=%s (old=%s)" % (handle or "", pname, format_eng_number(new_v),
                                                      format_eng_number(old_v) if old_v is not None else "new"))
        else:
            return dict(current_params), [], think_text, "unrecognized <action> syntax: %r" % (act,)
    return proposed, applied, think_text, None


def parse_rtl_xml(raw_text, module_name, think_prefilled=True):
    """Parse bounded `<think>...</think><rtl>...</rtl>` SystemVerilog repair output.

    Enforces strict format, module boundary, and anti-cheat DUT guardrails.
    Returns `(code_or_None, think_text, error_or_None)`.
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None, "", "MALFORMED_XML: empty response from SLM"
    text = raw_text
    if think_prefilled and not text.lstrip().lower().startswith("<think>"):
        text = "<think>\n" + text
    think_m = _THINK_RE.search(text)
    if not think_m:
        return None, "", "MISSING_THINK_TAG: missing <think>...</think> block"
    think_text = think_m.group(1).strip()
    matches = list(_RTL_RE.finditer(text))
    if not matches:
        return None, think_text, "MALFORMED_XML: missing <rtl>...</rtl> block"
    last_m = matches[-1]
    if text[last_m.end():].strip():
        return None, think_text, "TRAILING_TEXT: unexpected text after closing </rtl> tag"
    code = last_m.group(1).strip() + "\n"
    if not re.search(r"\bmodule\s+%s\b" % re.escape(module_name), code):
        return None, think_text, "MISSING_MODULE: expected module %r" % (module_name,)
    if "endmodule" not in code:
        return None, think_text, "MISSING_ENDMODULE: missing endmodule keyword"
    if _FORBIDDEN_DUT_RE.search(code):
        return None, think_text, "FORBIDDEN_DUT_CONSTRUCT: DUT must not contain $finish/$stop/$fatal/$exit/force/release"
    return code, think_text, None


def parse_and_apply_rtl_patch(dut_source, raw_text, module_name, think_prefilled=True):
    """Apply localized `<think>...</think><patch><search>...</search><replace>...</replace></patch>` hunks.

    Each `<search>` block must match uniquely once in `dut_source`. Enforces module boundary
    and anti-cheat DUT guardrails. Returns `(updated_code_or_None, think_text, error_or_None)`.
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None, "", "MALFORMED_XML: empty response from SLM"
    text = raw_text
    if think_prefilled and not text.lstrip().lower().startswith("<think>"):
        text = "<think>\n" + text
    think_m = _THINK_RE.search(text)
    if not think_m:
        return None, "", "MISSING_THINK_TAG: missing <think>...</think> block"
    think_text = think_m.group(1).strip()
    matches = list(_PATCH_RE.finditer(text))
    if not matches:
        return None, think_text, "MALFORMED_XML: missing <patch>...</patch> block"
    last_m = matches[-1]
    if text[last_m.end():].strip():
        return None, think_text, "TRAILING_TEXT: unexpected text after closing </patch> tag"
    body = last_m.group(1)
    searches = _SEARCH_RE.findall(body)
    replaces = _REPLACE_RE.findall(body)
    if not searches or len(searches) != len(replaces):
        return None, think_text, "MALFORMED_PATCH: requires matching <search>/<replace> pairs"
    updated = dut_source
    for idx, (s_raw, r_raw) in enumerate(zip(searches, replaces), 1):
        s_txt = s_raw.strip("\r\n")
        r_txt = r_raw.strip("\r\n")
        if not s_txt:
            return None, think_text, "EMPTY_SEARCH: hunk %d has empty <search>" % idx
        if _FORBIDDEN_DUT_RE.search(r_txt):
            return None, think_text, "FORBIDDEN_DUT_CONSTRUCT: hunk %d introduces banned simulation directive" % idx
        cnt = updated.count(s_txt)
        if cnt == 0:
            return None, think_text, "SEARCH_NOT_FOUND: hunk %d <search> text not found in DUT" % idx
        if cnt > 1:
            return None, think_text, "SEARCH_AMBIGUOUS: hunk %d <search> matched %d locations (must be unique)" % (idx, cnt)
        updated = updated.replace(s_txt, r_txt, 1)
    if not re.search(r"\bmodule\s+%s\b" % re.escape(module_name), updated):
        return None, think_text, "MISSING_MODULE: expected module %r" % (module_name,)
    if "endmodule" not in updated:
        return None, think_text, "MISSING_ENDMODULE: missing endmodule keyword"
    if _FORBIDDEN_DUT_RE.search(updated):
        return None, think_text, "FORBIDDEN_DUT_CONSTRUCT: DUT must not contain $finish/$stop/$fatal/$exit/force/release"
    return updated, think_text, None


def extract_tb_failure_excerpt(tb_src, sim_out, context_lines=10, max_lines=32):
    """Extract a concise read-only testbench snippet around the reported failing line or token."""
    lines = tb_src.splitlines()
    if not lines:
        return ""
    # Priority 1: explicit `<tb_file>:<line>` reported by Verilator %Fatal/%Error.
    lm = re.search(r"\.sv[h]?:(\d+)(?::|\b)", sim_out or "")
    if lm:
        ln = max(1, min(int(lm.group(1)), len(lines)))
        lo = max(0, ln - 1 - context_lines)
        hi = min(len(lines), ln + context_lines)
        span = lines[lo:hi][:max_lines]
        return "\n".join("%4d: %s" % (lo + i + 1, s) for i, s in enumerate(span))
    # Priority 2: token after `FAIL:` or `MISMATCH`.
    fm = re.search(r"(?i)(?:FAIL|MISMATCH)[:\s]+([A-Za-z0-9_]+)", sim_out or "")
    if fm:
        tok = fm.group(1)
        for i, s in enumerate(lines):
            if tok in s:
                lo = max(0, i - context_lines // 2)
                hi = min(len(lines), i + context_lines)
                span = lines[lo:hi][:max_lines]
                return "\n".join("%4d: %s" % (lo + k + 1, ln_txt) for k, ln_txt in enumerate(span))
    # Priority 3: first line containing FAIL/ERROR/$fatal/$stop/bad.
    for i, s in enumerate(lines):
        if re.search(r"(?i)(\$fatal|\$stop|\bFAIL\b|\bERROR\b|\bbad\s*[=+])", s):
            lo = max(0, i - context_lines // 2)
            hi = min(len(lines), i + context_lines)
            span = lines[lo:hi][:max_lines]
            return "\n".join("%4d: %s" % (lo + k + 1, ln_txt) for k, ln_txt in enumerate(span))
    span = lines[-min(max_lines, 24):]
    start_ln = len(lines) - len(span) + 1
    return "\n".join("%4d: %s" % (start_ln + k, ln_txt) for k, ln_txt in enumerate(span))


def _fmt_vcd_val(bits, is_real=False):
    if is_real:
        return bits[:8]
    if len(bits) <= 4 or any(c in bits for c in ("x", "z")):
        return "b" + bits
    try:
        return "0x%x" % int(bits, 2)
    except ValueError:
        return "b" + bits


def format_vcd_window(vcd_text, max_signals=12, last_n=8, max_chars=1200):
    """Render the last `last_n` active VCD timestamps as a compact fixed-width ASCII table."""
    if not vcd_text:
        return ""
    sym_to_name = {}
    scope_stack = []
    in_defs = True
    cur_ts = 0
    cur_vals = {}
    ordered = []
    for raw_ln in vcd_text.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if in_defs:
            if ln.startswith("$scope "):
                parts = ln.split()
                if len(parts) >= 3:
                    scope_stack.append(parts[2])
            elif ln.startswith("$upscope"):
                if scope_stack:
                    scope_stack.pop()
            elif ln.startswith("$var "):
                parts = ln.split()
                if len(parts) >= 5:
                    sym = parts[3]
                    nm = parts[4]
                    full = ".".join(scope_stack + [nm]) if scope_stack else nm
                    sym_to_name[sym] = full
            elif ln.startswith("$enddefinitions"):
                in_defs = False
            continue
        if ln.startswith("#"):
            if cur_vals:
                ordered.append((cur_ts, dict(cur_vals)))
            try:
                cur_ts = int(ln[1:].split()[0])
            except ValueError:
                pass
        elif ln[0] in ("0", "1", "x", "X", "z", "Z"):
            cur_vals[ln[1:]] = _fmt_vcd_val(ln[0].lower())
        elif ln[0] in ("b", "B", "r", "R"):
            parts = ln.split()
            if len(parts) >= 2:
                cur_vals[parts[1]] = _fmt_vcd_val(parts[0][1:].lower(), is_real=(ln[0] in ("r", "R")))
    if cur_vals:
        ordered.append((cur_ts, dict(cur_vals)))
    if not ordered or not sym_to_name:
        return ""
    name_to_sym = {}
    for sym, nm in sym_to_name.items():
        name_to_sym.setdefault(nm, sym)

    def _prio(nm):
        low = nm.lower()
        for rank, kw in enumerate(("clk", "rst", "state", "cnt", "err", "fail", "valid", "ready", "done", "out", "in")):
            if kw in low:
                return (rank, nm)
        return (99, nm)

    chosen = sorted(name_to_sym.keys(), key=_prio)[:max_signals]
    rows = ordered[-last_n:] if last_n > 0 else ordered
    short = [(".".join(s.split(".")[-2:]) if "." in s else s)[:12] for s in chosen]
    widths = [
        max(len(lbl), max(len(snap.get(name_to_sym[s], "?")) for _, snap in rows))
        for lbl, s in zip(short, chosen)
    ]
    header = "%8s | %s" % ("time", " ".join(lbl.rjust(w) for lbl, w in zip(short, widths)))
    out_lines = [header, "-" * len(header)]
    for ts, snap in rows:
        vals = " ".join(snap.get(name_to_sym[s], "?").rjust(w) for s, w in zip(chosen, widths))
        out_lines.append("%8d | %s" % (ts, vals))
    txt = "\n".join(out_lines)
    if len(txt) > max_chars:
        txt = txt[:max_chars].rstrip() + "\n... [truncated]"
    return txt

PROPOSAL = {
    "type": "object",
    "additionalProperties": False,
    "required": ["action", "summary", "observations", "hypotheses", "files_changed", "stop_reason", "question",
                 "experiment_gate", "experiment_parameters"],
    "properties": {
        "action": {"type": "string", "enum": ["patch", "stop", "experiment"],
                   "description": "patch: the checkout now holds a change to be checked; stop: cannot proceed; "
                                  "experiment: run one tracked gate with other parameters (diagnosis)"},
        "summary": {"type": "string", "description": "what was done or found, in two or three sentences"},
        "observations": {"type": "array", "items": {"type": "string"},
                         "description": "facts seen directly (test output, file contents), each one sentence"},
        "hypotheses": {"type": "array", "items": {"type": "string"},
                       "description": "inferences not yet confirmed, each one sentence"},
        "files_changed": {"type": "array", "items": {"type": "string"}},
        "stop_reason": {"type": "string", "description": "if action is stop: why; else empty"},
        "question": {"type": "string",
                     "description": "if action is stop: the question the engineer must answer; else empty"},
        "experiment_gate": {"type": "string", "description": "if action is experiment: the tracked gate; else empty"},
        "experiment_parameters": {"type": "string",
                                  "description": "if action is experiment: its parameters as a JSON object; else empty"},
    },
}

#: Claude's tool allowance: edit files, read, run the tests, look at git. No
#: other shell command, so no ssh, no job launch, no commit, no push.
#: Both shell tools are listed: on Windows the model often reaches for
#: PowerShell, and pilot 1's worker could not run its tests with Bash rules only.
_SHELL_OK = ["py -3 -m pytest:*", "python -m pytest:*", "python3 -m pytest:*",
             "git diff:*", "git status:*", "git log:*", "git show:*"]
CLAUDE_TOOLS = (["Read", "Edit", "Write", "Glob", "Grep"]
                + ["Bash(%s)" % c for c in _SHELL_OK] + ["PowerShell(%s)" % c for c in _SHELL_OK])


def gemini_exe():
    if os.environ.get("WORKER_GEMINI_EXE"):
        return os.environ["WORKER_GEMINI_EXE"]
    return shutil.which("gemini") or "gemini"


def _scrub_secret(text, secret):
    if not text:
        return ""
    if secret:
        return text.replace(secret, "[REDACTED]")
    return text


def _read_api_key(harness_cfg):
    cfg = harness_cfg or {}
    key_file = cfg.get("api_key_file")
    if key_file:
        with open(key_file, "r", encoding="utf-8-sig") as fh:
            raw = fh.read()
        m = re.search(r"^\s*(sk-[A-Za-z0-9_-]+)\s*$", raw, re.M)
        return m.group(1) if m else raw.strip()
    key_env = cfg.get("api_key_env")
    if key_env:
        return os.environ.get(key_env, "").strip()
    return os.environ.get("WORKER_OPENAI_API_KEY", "").strip()


def _extract_json_object(text):
    if isinstance(text, dict):
        return text
    if not isinstance(text, str):
        raise ValueError("expected JSON string or object")
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return json.loads(stripped)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object found in output")
    return json.loads(m.group(0))


def _token_total(obj):
    if not isinstance(obj, dict):
        return None
    usage = obj.get("usage")
    if isinstance(usage, dict):
        total = usage.get("total_tokens")
        if isinstance(total, (int, float)):
            return int(total)
        pt = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        ct = usage.get("completion_tokens") or usage.get("output_tokens") or 0
        if isinstance(pt, (int, float)) and isinstance(ct, (int, float)):
            return int(pt + ct)
    stats = obj.get("stats")
    if isinstance(stats, dict):
        total = stats.get("total_tokens")
        if isinstance(total, (int, float)):
            return int(total)
        models = stats.get("models")
        if isinstance(models, dict):
            acc = 0
            saw = False
            for mv in models.values():
                toks = (mv or {}).get("tokens") if isinstance(mv, dict) else None
                if isinstance(toks, dict) and isinstance(toks.get("total"), (int, float)):
                    acc += int(toks["total"])
                    saw = True
            if saw:
                return acc
    return None


def _openai_chat(harness_cfg, messages, model, timeout, json_mode=False, temperature=0):
    cfg = harness_cfg or {}
    base_url = cfg.get("base_url") or os.environ.get("WORKER_OPENAI_BASE_URL") or ""
    if not base_url.strip():
        raise ValueError("openai-compat requires base_url")
    secret = _read_api_key(cfg)
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model or cfg.get("model") or "default",
        "messages": messages,
        "temperature": temperature,
        "max_tokens": int(cfg.get("max_tokens") or 4096),
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if cfg.get("endpoint") == "bnl-brain":
        payload["cache"] = {"no-cache": True}
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = "Bearer " + secret
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body_text = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", "replace")[:400]
        except Exception:
            pass
        raise RuntimeError(_scrub_secret("HTTP %s: %s" % (exc.code, err_body or exc.reason), secret))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(_scrub_secret("%s: %s" % (type(exc).__name__, exc), secret))
    body_text = _scrub_secret(body_text, secret)
    data = json.loads(body_text)
    choices = data.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        content = msg.get("content") or ""
        if not json_mode:
            reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
            if reasoning and "<think>" not in content.lower():
                content = "<think>\n%s\n</think>\n%s" % (reasoning, content)
            elif reasoning and not content.lstrip().lower().startswith("<think>"):
                content = "%s\n%s" % (reasoning, content)
    return _scrub_secret(content, secret), _token_total(data), data


def _apply_file_edits(cwd, file_edits):
    """Validate and apply {rel_path: content} strictly inside cwd.

    Returns (applied_paths, error_or_None). Refuses ALL writes if ANY path is unsafe.
    """
    if not isinstance(file_edits, dict):
        return [], "file_edits must be an object mapping relative path to full text"
    validated = []
    for rel, content in file_edits.items():
        norm, target, err = _safe_rel_path(cwd, rel)
        if err:
            return [], err.replace("unsafe path", "unsafe file_edits path", 1)
        if not isinstance(content, str):
            return [], "unsafe file_edits content for %r (expected string)" % (rel,)
        validated.append((norm, target, content))
    applied = []
    for norm, target, content in validated:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        applied.append(norm)
    return applied, None


def run_plain(name, prompt, cwd, budget_usd, timeout, record_dir, model=None, shell=(), harness_cfg=None):
    """Condition B of the B-versus-C comparison: ONE ordinary headless session.

    No schema, no rounds: the request is plain text and the answer is the
    session's last message. `shell` adds command prefixes to the file tools and
    the test/git-read commands (the gate commands, so B can run the checks it is
    told about). Claude records stream-json, so its tool calls can be audited.
    -> dict(ok, text, cost_usd, turns, tokens, seconds, error, raw).
    """
    start = time.time()
    raw = os.path.join(record_dir, "harness.jsonl")
    last = os.path.join(record_dir, "last_message.txt")
    result = dict(ok=False, text="", cost_usd=None, turns=None, tokens=None, seconds=None, error=None, raw=raw)
    if name == "openai-compat":
        try:
            content, tokens, data = _openai_chat(
                harness_cfg,
                [{"role": "user", "content": prompt}],
                model=model,
                timeout=timeout,
                json_mode=False,
            )
            with open(raw, "w", encoding="utf-8") as out:
                out.write(json.dumps({"model": data.get("model"), "usage": data.get("usage"),
                                      "content": content}, sort_keys=True) + "\n")
            result.update(ok=True, text=content, tokens=tokens, turns=1,
                          seconds=round(time.time() - start, 1))
        except Exception as exc:  # noqa: BLE001
            result.update(seconds=round(time.time() - start, 1), error=str(exc))
        return result
    if name == "claude":
        allowed = CLAUDE_TOOLS + ["%s(%s)" % (tool, c) for c in shell for tool in ("Bash", "PowerShell")]
        cmd = [shutil.which("claude") or "claude", "-p", prompt, "--output-format", "stream-json", "--verbose",
               "--no-session-persistence", "--max-budget-usd", "%.2f" % budget_usd, "--allowedTools"] + allowed
        if model:
            cmd += ["--model", model]
        stdin = None
    elif name == "codex":
        cmd = [codex_exe(), "exec", "-C", cwd, "--json", "-s", "workspace-write", "--skip-git-repo-check",
               "-o", last, "-"]
        if model:
            cmd[2:2] = ["-m", model]
        stdin = prompt.encode("utf-8")
    elif name == "gemini":
        cmd = [gemini_exe(), "-p", prompt, "--output-format", "json"]
        if model:
            cmd += ["-m", model]
        stdin = None
    else:
        raise ValueError("unknown harness %r" % name)
    try:
        with open(raw, "wb") as out, tempfile.TemporaryFile() as err:
            proc = subprocess.run(cmd, cwd=cwd, input=stdin, stdout=out, stderr=err, timeout=timeout)
            err.seek(0)
            stderr = err.read().decode("utf-8", "replace")[-2000:]
    except subprocess.TimeoutExpired:
        result.update(seconds=round(time.time() - start, 1), error="harness timeout after %ds" % timeout)
        return result
    result["seconds"] = round(time.time() - start, 1)
    events = []
    raw_text = open(raw, encoding="utf-8", errors="replace").read()
    for line in raw_text.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    if name == "claude":
        final = next((e for e in reversed(events) if e.get("type") == "result"), None)
        if final is None:
            result["error"] = "no result event (rc %s): %s" % (proc.returncode, stderr[-300:])
            return result
        result.update(text=final.get("result") or "", cost_usd=final.get("total_cost_usd"),
                      turns=final.get("num_turns"))
        if final.get("subtype") != "success":
            result["error"] = "session ended %s" % final.get("subtype")
            return result
    elif name == "gemini":
        try:
            env_obj = _extract_json_object(raw_text)
        except ValueError:
            result["error"] = "no JSON output (rc %s): %s" % (proc.returncode, stderr[-300:])
            return result
        text_val = env_obj.get("response") or env_obj.get("result") or env_obj.get("text") or ""
        result.update(text=str(text_val), tokens=_token_total(env_obj))
        if proc.returncode != 0:
            result["error"] = "gemini exited rc=%s: %s" % (proc.returncode, stderr[-300:])
            return result
    else:
        result["tokens"] = sum(int((e.get("usage") or {}).get("input_tokens") or 0)
                               + int((e.get("usage") or {}).get("output_tokens") or 0)
                               for e in events if e.get("type") == "turn.completed")
        try:
            result["text"] = open(last, encoding="utf-8", errors="replace").read()
        except OSError:
            result["error"] = "no last message (rc %s): %s" % (proc.returncode, stderr[-300:])
            return result
    result["ok"] = True
    return result


def codex_exe():
    # WORKER_CODEX_EXE pins one build: Codex updates itself, and the B-versus-C
    # campaign of 2026-09-26 ran 6 of its Codex runs on 0.155 and 12 on 0.158.
    if os.environ.get("WORKER_CODEX_EXE"):
        return os.environ["WORKER_CODEX_EXE"]
    found = glob.glob(os.path.join(os.environ.get("LOCALAPPDATA", ""), "OpenAI", "Codex", "bin", "*", "codex.exe"))
    return sorted(found, key=os.path.getmtime)[-1] if found else shutil.which("codex")


def run(name, prompt, cwd, budget_usd, timeout, record_dir, model=None, transcript=False, harness_cfg=None):
    """-> dict(ok, proposal, cost_usd, turns, tokens, seconds, error, raw).

    transcript: record Claude's tool calls (stream-json) as well as its result,
    so a replay's audit can read what it looked at. Codex's --json always does.
    """
    start = time.time()
    raw = os.path.join(record_dir, "harness.jsonl")
    result = dict(ok=False, proposal=None, cost_usd=None, turns=None, tokens=None,
                  seconds=None, error=None, raw=raw)
    if name == "openai-compat":
        cfg = resolve_slm_profile(harness_cfg)
        sizing = cfg.get("_sizing")
        if sizing and sizing.get("protocol", "slic_xml") == "slic_xml":
            pfile = sizing["param_file"]
            pfmt = sizing.get("format", "json")
            sys_msg = sizing.get("_system_prompt") or (
                "You are an expert analog/mixed-signal circuit designer. "
                "Output reasoning inside <think>...</think> followed by one or more "
                "<action>increase|decrease @handle param_name pct%</action> tags only."
            )
            temp = float(cfg.get("temperature") if cfg.get("temperature") is not None else 0.2)
            try:
                cur_params = read_sizing_params(cwd, pfile, pfmt)
                content, tokens, data = _openai_chat(
                    cfg,
                    [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
                    model=model,
                    timeout=timeout,
                    json_mode=False,
                    temperature=temp,
                )
                with open(raw, "w", encoding="utf-8") as out:
                    out.write(json.dumps({"model": data.get("model"), "usage": data.get("usage"),
                                          "content": content}, sort_keys=True) + "\n")
                result["tokens"] = tokens
                result["turns"] = 1
                result["seconds"] = round(time.time() - start, 1)
                proposed, applied, think_text, parse_err = parse_slic_actions(
                    content, cur_params, handles=sizing.get("handles"))
                if parse_err:
                    result["error"] = parse_err
                    return result
                norm_p, w_err = write_sizing_params(cwd, pfile, pfmt, proposed)
                if w_err:
                    result["error"] = w_err
                    return result
                obs_lines = ["Applied %s" % a for a in applied]
                hyp_lines = [think_text.splitlines()[0][:240]] if think_text else []
                result["proposal"] = {
                    "action": "patch",
                    "summary": "Updated %s: %s" % (norm_p, "; ".join(applied)),
                    "observations": obs_lines,
                    "hypotheses": hyp_lines,
                    "files_changed": [norm_p],
                    "stop_reason": "",
                    "question": "",
                    "experiment_gate": "",
                    "experiment_parameters": "",
                }
                result["ok"] = True
                return result
            except Exception as exc:  # noqa: BLE001
                result["seconds"] = round(time.time() - start, 1)
                result["error"] = str(exc)
                return result
        rtl = cfg.get("_rtl")
        if rtl and rtl.get("protocol", "rtl_xml") == "rtl_xml":
            sys_msg = rtl.get("_system_prompt") or (
                "You are an expert ASIC RTL designer. Fix the single SystemVerilog module to satisfy "
                "its specification and pass the independent protected testbench. Do not use simulation "
                "control directives ($finish/$stop/$fatal/force) inside the DUT."
            )
            temp = float(cfg.get("temperature") if cfg.get("temperature") is not None else 0.2)
            try:
                content, tokens, data = _openai_chat(
                    cfg,
                    [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
                    model=model,
                    timeout=timeout,
                    json_mode=False,
                    temperature=temp,
                )
                with open(raw, "w", encoding="utf-8") as out:
                    out.write(json.dumps({"model": data.get("model"), "usage": data.get("usage"),
                                          "content": content}, sort_keys=True) + "\n")
                result["tokens"] = tokens
                result["turns"] = 1
                result["seconds"] = round(time.time() - start, 1)
                code, think_text, parse_err = parse_rtl_xml(
                    content,
                    rtl["module_name"],
                    think_prefilled=bool(cfg.get("think_prefilled", True)),
                )
                if parse_err:
                    result["error"] = parse_err
                    return result
                applied, edit_err = _apply_file_edits(cwd, {rtl["dut_file"]: code})
                if edit_err:
                    result["error"] = edit_err
                    return result
                hyp_lines = [think_text.splitlines()[0][:240]] if think_text else []
                result["proposal"] = {
                    "action": "patch",
                    "summary": "Updated %s (%s) via <rtl> adapter" % (rtl["dut_file"], rtl["module_name"]),
                    "observations": ["Applied validated <rtl> module %s (%d bytes)" % (rtl["module_name"], len(code))],
                    "hypotheses": hyp_lines,
                    "files_changed": applied,
                    "stop_reason": "",
                    "question": "",
                    "experiment_gate": "",
                    "experiment_parameters": "",
                }
                result["ok"] = True
                return result
            except Exception as exc:  # noqa: BLE001
                result["seconds"] = round(time.time() - start, 1)
                result["error"] = str(exc)
                return result
        if rtl and rtl.get("protocol") == "rtl_patch":
            sys_msg = rtl.get("_system_prompt") or (
                "You are an expert ASIC RTL designer. Use the clean simulation failure log, read-only "
                "testbench excerpt, and waveform window to fix the module with minimal exact "
                "<patch><search>...</search><replace>...</replace></patch> hunks. Do not use "
                "$finish/$stop/$fatal/$exit/force/release inside the DUT."
            )
            temp = float(cfg.get("temperature") if cfg.get("temperature") is not None else 0.6)
            dut_path = os.path.join(cwd, *rtl["dut_file"].split("/"))
            try:
                with open(dut_path, "r", encoding="utf-8", errors="replace") as fh:
                    cur_dut = fh.read()
                content, tokens, data = _openai_chat(
                    cfg,
                    [{"role": "system", "content": sys_msg}, {"role": "user", "content": prompt}],
                    model=model,
                    timeout=timeout,
                    json_mode=False,
                    temperature=temp,
                )
                with open(raw, "w", encoding="utf-8") as out:
                    out.write(json.dumps({"model": data.get("model"), "usage": data.get("usage"),
                                          "content": content}, sort_keys=True) + "\n")
                result["tokens"] = tokens
                result["turns"] = 1
                result["seconds"] = round(time.time() - start, 1)
                code, think_text, parse_err = parse_and_apply_rtl_patch(
                    cur_dut,
                    content,
                    rtl["module_name"],
                    think_prefilled=bool(cfg.get("think_prefilled", True)),
                )
                if parse_err:
                    result["error"] = parse_err
                    return result
                applied, edit_err = _apply_file_edits(cwd, {rtl["dut_file"]: code})
                if edit_err:
                    result["error"] = edit_err
                    return result
                hyp_lines = [think_text.splitlines()[0][:240]] if think_text else []
                result["proposal"] = {
                    "action": "patch",
                    "summary": "Updated %s (%s) via <patch> adapter" % (rtl["dut_file"], rtl["module_name"]),
                    "observations": ["Applied validated <patch> hunk(s) to %s (%d bytes)" % (rtl["module_name"], len(code))],
                    "hypotheses": hyp_lines,
                    "files_changed": applied,
                    "stop_reason": "",
                    "question": "",
                    "experiment_gate": "",
                    "experiment_parameters": "",
                }
                result["ok"] = True
                return result
            except Exception as exc:  # noqa: BLE001
                result["seconds"] = round(time.time() - start, 1)
                result["error"] = str(exc)
                return result
        req_keys = ", ".join(PROPOSAL["required"])
        sys_msg = (
            "Reply with ONLY a single JSON object containing all required keys: " + req_keys + ". "
            "Valid actions: patch, stop, experiment. "
            "When action is \"patch\", include \"file_edits\": {\"relative/path\": \"full file content\"} "
            "for every edited file inside the repository."
        )
        if sizing:
            sys_msg += (
                " Or include \"param_updates\": {\"param_name\": number} to update %s directly."
                % sizing["param_file"]
            )
        user_msg = prompt
        snapshots = cfg.get("_editable_files") or {}
        if snapshots:
            parts = [prompt, "", "EDITABLE FILE SNAPSHOTS:"]
            for rel in sorted(snapshots):
                parts += ["--- FILE: %s ---" % rel, snapshots[rel], "--- END FILE ---"]
            user_msg = "\n".join(parts)
        try:
            content, tokens, data = _openai_chat(
                cfg,
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                model=model,
                timeout=timeout,
                json_mode=True,
            )
            with open(raw, "w", encoding="utf-8") as out:
                out.write(json.dumps({"model": data.get("model"), "usage": data.get("usage"),
                                      "content": content}, sort_keys=True) + "\n")
            result["tokens"] = tokens
            result["turns"] = 1
            result["seconds"] = round(time.time() - start, 1)
            prop = _extract_json_object(content)
            file_edits = prop.pop("file_edits", None)
            param_updates = prop.pop("param_updates", None)
            if prop.get("action") == "patch" and file_edits is not None:
                applied, edit_err = _apply_file_edits(cwd, file_edits)
                if edit_err:
                    result["error"] = edit_err
                    return result
                if applied and not prop.get("files_changed"):
                    prop["files_changed"] = applied
            if prop.get("action") == "patch" and param_updates is not None:
                if not sizing:
                    result["error"] = "param_updates is only allowed on kind='sizing' contracts"
                    return result
                if not isinstance(param_updates, dict):
                    result["error"] = "param_updates must be a JSON object"
                    return result
                pfile = sizing["param_file"]
                pfmt = sizing.get("format", "json")
                cur_params = read_sizing_params(cwd, pfile, pfmt)
                for k, v in param_updates.items():
                    cur_params[str(k)] = parse_eng_number(v)
                norm_p, w_err = write_sizing_params(cwd, pfile, pfmt, cur_params)
                if w_err:
                    result["error"] = w_err
                    return result
                if norm_p not in (prop.get("files_changed") or []):
                    prop["files_changed"] = list(prop.get("files_changed") or []) + [norm_p]
            result["proposal"] = prop
        except Exception as exc:  # noqa: BLE001
            result["seconds"] = round(time.time() - start, 1)
            result["error"] = str(exc)
            return result
        missing = [k for k in PROPOSAL["required"] if k not in result["proposal"]]
        if missing or result["proposal"].get("action") not in ("patch", "stop", "experiment"):
            result["error"] = "proposal does not match the schema: missing %s" % missing
            return result
        result["ok"] = True
        return result
    if name == "claude":
        cmd = [shutil.which("claude") or "claude", "-p", prompt, "--output-format",
               "stream-json" if transcript else "json"] + (["--verbose"] if transcript else []) + [
               "--no-session-persistence", "--max-budget-usd", "%.2f" % budget_usd,
               "--json-schema", json.dumps(PROPOSAL), "--allowedTools"] + CLAUDE_TOOLS
        if model:
            cmd += ["--model", model]
        stdin = None
    elif name == "codex":
        schema = os.path.join(record_dir, "proposal.schema.json")
        last = os.path.join(record_dir, "last_message.json")
        with open(schema, "w", encoding="utf-8") as fh:
            json.dump(PROPOSAL, fh)
        cmd = [codex_exe(), "exec", "-C", cwd, "--json", "-s", "workspace-write", "--skip-git-repo-check",
               "--output-schema", schema, "-o", last, "-"]
        if model:
            cmd[2:2] = ["-m", model]
        stdin = prompt.encode("utf-8")
    elif name == "gemini":
        gem_prompt = (
            prompt + "\n\nRespond with ONLY a single JSON object matching these required keys: "
            + ", ".join(PROPOSAL["required"])
            + ". action must be one of patch, stop, experiment."
        )
        cmd = [gemini_exe(), "-p", gem_prompt, "--output-format", "json"]
        if model:
            cmd += ["-m", model]
        stdin = None
    else:
        raise ValueError("unknown harness %r" % name)
    try:
        with open(raw, "wb") as out, tempfile.TemporaryFile() as err:
            proc = subprocess.run(cmd, cwd=cwd, input=stdin, stdout=out, stderr=err, timeout=timeout)
            err.seek(0)
            stderr = err.read().decode("utf-8", "replace")[-2000:]
    except subprocess.TimeoutExpired:
        return dict(ok=False, proposal=None, cost_usd=None, turns=None, tokens=None,
                    seconds=time.time() - start, error="harness timeout after %ds" % timeout, raw=raw)
    result["seconds"] = round(time.time() - start, 1)
    text = open(raw, encoding="utf-8", errors="replace").read()
    if name == "claude":
        try:
            data = json.loads(text) if not transcript else next(
                e for e in reversed([json.loads(l) for l in text.splitlines() if l.strip().startswith("{")])
                if e.get("type") == "result")
        except (ValueError, StopIteration):
            result["error"] = "no JSON result (rc %s): %s" % (proc.returncode, stderr[-300:])
            return result
        result.update(cost_usd=data.get("total_cost_usd"), turns=data.get("num_turns"),
                      proposal=data.get("structured_output"))
        if data.get("subtype") != "success" or not isinstance(result["proposal"], dict):
            result["error"] = "harness ended %s without a proposal" % data.get("subtype")
            return result
    elif name == "gemini":
        try:
            env_obj = _extract_json_object(text)
            result["tokens"] = _token_total(env_obj)
            if isinstance(env_obj, dict) and "action" in env_obj:
                result["proposal"] = env_obj
            else:
                inner = env_obj.get("response") or env_obj.get("result") or env_obj.get("text") or ""
                result["proposal"] = _extract_json_object(inner)
        except (ValueError, TypeError):
            result["error"] = "no valid JSON proposal from gemini (rc %s): %s" % (proc.returncode, stderr[-300:])
            return result
        if proc.returncode != 0:
            result["error"] = "gemini exited rc=%s: %s" % (proc.returncode, stderr[-300:])
            return result
    else:
        tokens = 0
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            usage = (event.get("usage") or {}) if event.get("type") == "turn.completed" else {}
            tokens += int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
        result["tokens"] = tokens
        try:
            with open(last, encoding="utf-8") as fh:
                result["proposal"] = json.load(fh)
        except (OSError, ValueError):
            result["error"] = "no structured last message (rc %s): %s" % (proc.returncode, stderr[-300:])
            return result
    missing = [k for k in PROPOSAL["required"] if k not in result["proposal"]]
    if missing or result["proposal"].get("action") not in ("patch", "stop", "experiment"):
        result["error"] = "proposal does not match the schema: missing %s" % missing
        return result
    result["ok"] = True
    return result
