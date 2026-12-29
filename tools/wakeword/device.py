"""The wake word as the Echo runs it: hassmic's decision (src/hassmic/wake_mww.c), its limits on a model
(mww_model.c) and on a manifest (mww_store.c), and a runner for the quantised streaming model.

Written from reading echo-dot-assist at commit 9392c6a (2026-12-29).  The decision and the checks need numpy only;
Runner needs ai_edge_litert and pymicro_features."""

from __future__ import annotations

import json
import re
import struct

import numpy as np

RATE = 16000
STEP_S = 0.01  # a feature window every 10 ms (mww.h:16)
FEATURE_SCALE = 0.0390625  # front end's integers x this = the floats of the training (mww_model.c:650)
HOLD = 33  # inferences without a detection after opening and after each detection (wake_mww.c:20)
MODEL_MAX = 1 << 20  # mww.h:57
CUTOFF_MIN, CUTOFF_MAX = 0.50, 0.99  # mww.h:59-60
WINDOW_MIN, WINDOW_MAX = 1, 20  # mww.h:61-62
MANIFEST_MAX = 8192  # mww_store.c:20

# ---------------------------------------------------------------- the decision


def window_sums(prob: np.ndarray, window: int) -> np.ndarray:
    """Sum of the last `window` probabilities (0..255) at each inference; -1 where there are not that many yet."""
    p = np.asarray(prob, dtype=np.int64)
    out = np.full(len(p), -1, dtype=np.int64)
    if len(p) >= window:
        c = np.concatenate([[0], np.cumsum(p)])
        out[window - 1 :] = c[window:] - c[:-window]
    return out


def detections(prob: np.ndarray, cutoff: float, window: int, hold: int = HOLD) -> list[int]:
    """Inferences at which the Echo wakes (wake_mww.c:81-92): the mean over the window passes int(cutoff x 255); then
    the window is empty again and nothing is taken for `hold` inferences, though they do fill the window."""
    thr = int(np.float32(cutoff) * 255) * window
    over = np.flatnonzero(window_sums(prob, window) > thr)
    out: list[int] = []
    free = hold  # the first inference that may wake
    for i in over:
        if i >= free:
            out.append(int(i))
            free = i + 1 + max(hold, window - 1)
    return out


def peak(prob: np.ndarray, window: int, lo: int = 0, hi: int | None = None) -> float:
    """The highest window mean (0..255) among the inferences lo..hi: the cutoff that would just miss it, x 255."""
    s = window_sums(prob, window)[max(lo, 0) : hi]
    return float(s.max()) / window if len(s) and s.max() >= 0 else 0.0


# ---------------------------------------------------------------- the manifest


def manifest(phrase: str, model: str, cutoff: float, window: int, author: str = "Alice", website: str = "") -> dict:
    """ESPHome's version 2 manifest, the part hassmic reads (mww_store.c:102-126) and what ESPHome wants besides."""
    return {
        "type": "micro",
        "wake_word": phrase,
        "author": author,
        "website": website,
        "model": model,
        "trained_languages": ["en"],
        "version": 2,
        "micro": {
            "probability_cutoff": round(cutoff, 2),
            "sliding_window_size": window,
            "feature_step_size": 10,
            "tensor_arena_size": 30000,
            "minimum_esphome_version": "2024.7.0",
        },
    }


def check_manifest(text: str) -> list[str]:
    """What hassmic or its plugin would refuse or change in this manifest."""
    bad = []
    if len(text.encode()) > MANIFEST_MAX:
        bad.append("longer than 8192 bytes")
    m = json.loads(text)
    micro = m.get("micro", {})
    if m.get("type") != "micro":
        bad.append("type is not micro")
    if not m.get("wake_word") or len(m["wake_word"].encode()) > 63:
        bad.append("wake_word missing or over 63 bytes")
    if not CUTOFF_MIN <= micro.get("probability_cutoff", 0) <= CUTOFF_MAX:
        bad.append("probability_cutoff outside 0.50 to 0.99 is moved to the nearest end")
    if not WINDOW_MIN <= micro.get("sliding_window_size", 5) <= WINDOW_MAX:
        bad.append("sliding_window_size outside 1 to 20")
    if micro.get("feature_step_size", 10) != 10:
        bad.append("feature_step_size is not 10")
    return bad


def good_id(name: str) -> bool:
    return re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name) is not None


# ---------------------------------------------------------------- the model file, against mww_model.c

OPS = {2: "CONCATENATION", 3: "CONV_2D", 4: "DEPTHWISE_CONV_2D", 9: "FULLY_CONNECTED", 14: "LOGISTIC", 22: "RESHAPE",
       45: "STRIDED_SLICE", 102: "SPLIT_V", 114: "QUANTIZE", 129: "CALL_ONCE", 142: "VAR_HANDLE", 143: "READ_VARIABLE",
       144: "ASSIGN_VARIABLE"}  # fmt: skip
TYPE = {0: "float32", 2: "int32", 3: "uint8", 4: "int64", 9: "int8", 13: "resource"}


class _Table:
    """Just enough of the flatbuffer format to read a .tflite without TensorFlow."""

    def __init__(self, buf: bytes, pos: int):
        self.b, self.p = buf, pos

    def _at(self, field: int) -> int:
        vt = self.p - struct.unpack_from("<i", self.b, self.p)[0]
        if 4 + 2 * field + 2 > struct.unpack_from("<H", self.b, vt)[0]:
            return 0
        o = struct.unpack_from("<H", self.b, vt + 4 + 2 * field)[0]
        return self.p + o if o else 0

    def num(self, field: int, fmt: str = "<i", default=0):
        a = self._at(field)
        return struct.unpack_from(fmt, self.b, a)[0] if a else default

    def _ref(self, at: int) -> int:
        return at + struct.unpack_from("<I", self.b, at)[0]

    def table(self, field: int) -> _Table | None:
        a = self._at(field)
        return _Table(self.b, self._ref(a)) if a else None

    def vector(self, field: int, fmt: str) -> list:
        a = self._at(field)
        if not a:
            return []
        v = self._ref(a)
        n = struct.unpack_from("<I", self.b, v)[0]
        return list(struct.unpack_from(f"<{n}{fmt}", self.b, v + 4))

    def tables(self, field: int) -> list[_Table]:
        a = self._at(field)
        if not a:
            return []
        v = self._ref(a)
        n = struct.unpack_from("<I", self.b, v)[0]
        return [_Table(self.b, self._ref(v + 4 + 4 * i)) for i in range(n)]


def check_model(data: bytes) -> tuple[list[str], dict]:
    """(what hassmic's interpreter would refuse, facts about the model).  The limits with their lines in mww_model.c:
    operators :65-66 and :382, two subgraphs :450, 512 tensors and 256 operators :71-72, 5 dimensions and 2^20 elements
    :200-206, tensor types :103 and :210, 12 inputs or outputs :401, 32 variables :368, input 1 x (1..16) x 40 int8
    :462, one uint8 or int8 output :463, constant filters :253 and :280, at most 32768 products a sum :263 and :287,
    no biases over 2^30 :176-180, no fused activation but ReLU, ReLU1, ReLU6 :432, none on a concatenation :419."""
    bad: list[str] = []
    if len(data) > MODEL_MAX:
        bad.append(f"{len(data)} bytes, over 1 MB")
    if data[4:8] != b"TFL3":
        return ["not a TensorFlow Lite model"], {}
    root = _Table(data, struct.unpack_from("<I", data, 0)[0])
    codes = [max(c.num(0, "<b"), c.num(3)) for c in root.tables(1)]
    subs, bufs = root.tables(2), root.tables(4)
    if not 1 <= len(subs) <= 2:
        bad.append(f"{len(subs)} subgraphs")
    used: dict[str, int] = {}
    variables, macs, facts = set(), 0, {}
    for si, sg in enumerate(subs):
        tens, ops = sg.tables(0), sg.tables(3)
        if len(tens) > 512:
            bad.append(f"{len(tens)} tensors")
        if len(ops) > 256:
            bad.append(f"{len(ops)} operators")
        shape = [t.vector(0, "i") for t in tens]
        typ = [t.num(1, "<b") for t in tens]
        const = [bool(bufs[t.num(2, "<I")].vector(0, "B")) if t.num(2, "<I") else False for t in tens]
        for i, (s, t) in enumerate(zip(shape, typ, strict=True)):
            if len(s) > 5 or any(d < 1 or d > 65536 for d in s) or int(np.prod(s or [1])) > 1 << 20:
                bad.append(f"tensor {i}: shape {s}")
            if t not in TYPE:
                bad.append(f"tensor {i}: type {t}")
        for k, o in enumerate(ops):
            code = codes[o.num(0, "<I")]
            name = OPS.get(code)
            used[name or f"operator {code}"] = used.get(name or f"operator {code}", 0) + 1
            if name is None:
                bad.append(f"operator {code} is not one hassmic knows")
                continue
            ins, outs, opt = o.vector(1, "i"), o.vector(2, "i"), o.table(4)
            if len(ins) > 12 or len(outs) > 12:
                bad.append(f"operator {k} ({name}): over 12 inputs or outputs")
            if name in ("CONV_2D", "DEPTHWISE_CONV_2D", "FULLY_CONNECTED"):
                f = shape[ins[1]]
                if typ[ins[0]] != 9 or typ[ins[1]] != 9 or typ[outs[0]] != 9:
                    bad.append(f"operator {k} ({name}): not int8")
                if not const[ins[1]]:
                    bad.append(f"operator {k} ({name}): filter is not constant")
                dot = f[1] if name == "FULLY_CONNECTED" else f[1] * f[2] * (f[3] if name == "CONV_2D" else 1)
                if dot > 32768:
                    bad.append(f"operator {k} ({name}): kernel too large")
                act = opt.num({"CONV_2D": 3, "DEPTHWISE_CONV_2D": 4, "FULLY_CONNECTED": 0}[name], "<b") if opt else 0
                if act > 3:
                    bad.append(f"operator {k} ({name}): activation {act}")
                if len(ins) > 2 and ins[2] >= 0:
                    t = tens[ins[2]]
                    raw = bytes(bufs[t.num(2, "<I")].vector(0, "B"))
                    if len(raw) and np.abs(np.frombuffer(raw, "<i4").astype(np.int64)).max() > 1 << 30:
                        bad.append(f"operator {k} ({name}): bias over 2^30")
                macs += int(np.prod(shape[outs[0]])) * dot
            if name in ("LOGISTIC", "QUANTIZE") and (typ[ins[0]] != 9 or typ[outs[0]] not in (3, 9)):
                bad.append(f"operator {k} ({name}): {TYPE.get(typ[ins[0]])} to {TYPE.get(typ[outs[0]])}")
            if name == "CONCATENATION" and opt and opt.num(1, "<b"):
                bad.append(f"operator {k} ({name}): activation")
            if name == "STRIDED_SLICE" and opt and (opt.num(2) or opt.num(3)):
                bad.append(f"operator {k} ({name}): ellipsis or new axis")
            if name == "VAR_HANDLE" and opt:
                variables.add((bytes(opt.vector(0, "B")), bytes(opt.vector(1, "B"))))
        if si == 0:
            ins, outs = sg.vector(1, "i"), sg.vector(2, "i")
            if len(ins) != 1 or len(outs) != 1:
                bad.append(f"{len(ins)} inputs, {len(outs)} outputs")
            else:
                i, o = shape[ins[0]], shape[outs[0]]
                if typ[ins[0]] != 9 or len(i) != 3 or i[0] != 1 or not 1 <= i[1] <= 16 or i[2] != 40:
                    bad.append(f"input {i} {TYPE.get(typ[ins[0]])}, not 1 x 1..16 x 40 int8")
                if typ[outs[0]] not in (3, 9) or int(np.prod(o)) != 1:
                    bad.append(f"output {o} {TYPE.get(typ[outs[0]])}, not one probability")
                facts.update(input=i, output=o, output_type=TYPE.get(typ[outs[0]]))
    if len(variables) > 32:
        bad.append(f"{len(variables)} variables")
    if any(len(c) + len(n) + 2 > 64 for c, n in variables):
        bad.append("a variable's name is over 62 bytes")
    facts.update(bytes=len(data), ops=used, variables=len(variables), macs=macs, activations=None)
    return bad, facts


# ---------------------------------------------------------------- running it


def features(pcm: np.ndarray) -> np.ndarray:
    """The front end's 40 integers per 10 ms window, for 16 kHz int16 (what hassmic's mww_features.c gives)."""
    from pymicro_features import MicroFrontend

    fe, raw, out, i = MicroFrontend(), np.asarray(pcm, dtype="<i2").tobytes(), [], 0
    while i + 320 <= len(raw):
        r = fe.process_samples(raw[i : i + 320])
        i += r.samples_read * 2
        if r.features:
            out.append(r.features)
    return np.rint(np.asarray(out, dtype=np.float32).reshape(-1, 40) / FEATURE_SCALE).astype(np.uint16)


class Runner:
    """The quantised streaming model, an inference per stride of features, its past carried along as on the Echo."""

    def __init__(self, path):
        self.path = str(path)
        self.open()
        i, o = self.it.get_input_details()[0], self.it.get_output_details()[0]
        self.i, self.o, self.shape = i["index"], o["index"], i["shape"]
        self.stride = int(i["shape"][1])
        self.scale, self.zp = i["quantization"]
        self.oscale, self.ozp = o["quantization"]

    def open(self):
        """As freshly loaded.  Not reset_all_variables(): that leaves zeros where the model starts from its zero point."""
        from ai_edge_litert.interpreter import Interpreter, OpResolverType

        # the reference kernels are what hassmic's arithmetic follows (mww_model.c:4-7)
        self.it = Interpreter(model_path=self.path, num_threads=1, experimental_op_resolver_type=OpResolverType.BUILTIN_REF)
        self.it.allocate_tensors()

    def probabilities(self, feats: np.ndarray, fresh: bool = True) -> np.ndarray:
        """0..255 per inference.  fresh: from a silent start, as after opening the model."""
        if fresh:
            self.open()
        n = len(feats) // self.stride
        # half to even, as nearbyint in mww_model.c:653
        q = np.rint(feats[: n * self.stride].astype(np.float64) * FEATURE_SCALE / self.scale) + self.zp
        q = np.clip(q, -128, 127).astype(np.int8).reshape(n, *self.shape)
        out = np.empty(n, dtype=np.float32)
        for k in range(n):
            self.it.set_tensor(self.i, q[k])
            self.it.invoke()
            out[k] = self.it.get_tensor(self.o).reshape(-1)[0]
        return np.clip(np.rint((out - self.ozp) * self.oscale * 256), 0, 255).astype(np.uint8)
