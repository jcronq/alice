"""Trains a model with microWakeWord on the sets that features.py made, and turns it into the quantised streaming
model hassmic runs.

    python train.py --mww MICROWAKEWORD_CHECKOUT --features PHRASE_FEATURES --long LONG_FEATURES --out DIR [--steps 20000]

The network is the MixedNet of microWakeWord's own notebook: it needs only operators that hassmic's interpreter has
(no residual connection, whose ADD it lacks, and no pooling).  Ends with DIR/model.tflite, checked against hassmic's
limits."""

from __future__ import annotations

import argparse
import os
import random
import runpy
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import device  # noqa: E402

NET = ["mixednet", "--pointwise_filters", "64,64,64,64", "--repeat_in_block", "1,1,1,1", "--mixconv_kernel_sizes", "[5],[7,11],[9,15],[23]",
       "--residual_connection", "0,0,0,0", "--first_conv_filters", "32", "--first_conv_kernel_size", "5", "--stride", "3"]  # fmt: skip


def config(a) -> dict:
    def s(d, weight, truth, cut="random", penalty=1.0):
        return dict(features_dir=str(d), sampling_weight=weight, penalty_weight=penalty, truth=truth, truncation_strategy=cut, type="mmap")

    n1 = a.steps * 6 // 10
    n2 = a.steps - n1
    return {
        "window_step_ms": 10,
        "train_dir": str(a.out / "run"),
        "features": [
            s(a.features / "positive", 4.0, True, "truncate_start"),
            s(a.features / "near", a.near, False),
            s(a.long / "speech", 5.0, False), s(a.long / "meeting", 6.0, False), s(a.long / "talk", 6.0, False),
            s(a.long / "music", 2.0, False), s(a.long / "noise", 1.5, False),
        ],
        "training_steps": [n1, n2],
        "positive_class_weight": [1.0],
        "negative_class_weight": [a.negative, a.negative * 2],
        "learning_rates": [0.001, 0.0001],
        "batch_size": 128,
        "time_mask_max_size": [5], "time_mask_count": [1], "freq_mask_max_size": [5], "freq_mask_count": [1],
        "eval_step_interval": a.every,
        "clip_duration_ms": 1500,
        "target_minimization": 0.9,
        "minimization_metric": None,
        "maximization_metric": "average_viable_recall",
    }  # fmt: skip


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mww", type=Path, required=True)
    p.add_argument("--features", type=Path, required=True)
    p.add_argument("--long", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--steps", type=int, default=20000)
    p.add_argument("--every", type=int, default=1000)
    p.add_argument("--near", type=float, default=6.0, help="share of similar words in a batch (the phrase has 4)")
    p.add_argument("--negative", type=float, default=10.0, help="weight of a false alarm against a miss, doubled at the end")
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--seed", type=int, default=1)
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "-1")
    sys.path.insert(0, str(a.mww))
    import numpy as np
    import tensorflow as tf
    import yaml

    tf.config.threading.set_intra_op_parallelism_threads(a.threads)
    tf.config.threading.set_inter_op_parallelism_threads(1)
    random.seed(a.seed)
    np.random.seed(a.seed)
    tf.keras.utils.set_random_seed(a.seed)
    cfg = a.out / "training.yaml"
    cfg.write_text(yaml.dump(config(a)))
    sys.argv = ["model_train_eval", "--training_config", str(cfg), "--train", "1", "--restore_checkpoint", "1",
                "--test_tflite_streaming_quantized", "0", *NET]  # fmt: skip
    ns = runpy.run_module("microwakeword.model_train_eval", run_name="__main__")
    # the conversion alone: microWakeWord's own test after it is replaced by measure.py
    utils, modes = ns["utils"], ns["modes"].Modes
    model = ns["model_module"].model(ns["flags"], shape=ns["config"]["training_input_shape"], batch_size=1)
    model.load_weights(str(a.out / "run" / "best_weights.weights.h5"))
    utils.convert_model_saved(model, ns["config"], folder="stream", mode=modes.STREAM_INTERNAL_STATE_INFERENCE)
    utils.convert_saved_model_to_tflite(ns["config"], audio_processor=ns["data_processor"], path_to_model=str(a.out / "run" / "stream"),
                                        folder=str(a.out / "run" / "quant"), fname="m.tflite", quantize=True)  # fmt: skip
    shutil.copy(a.out / "run" / "quant" / "m.tflite", a.out / "model.tflite")
    bad, facts = device.check_model((a.out / "model.tflite").read_bytes())
    print("hassmic:", "; ".join(bad) or "fits", facts, flush=True)


if __name__ == "__main__":
    main()
