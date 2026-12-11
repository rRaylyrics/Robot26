"""Score a four-view subtask judgment with local Jev-Vision-2B."""

import argparse
import json
from math import isfinite
from pathlib import Path
from statistics import median
from threading import Lock
from time import perf_counter

import torch
from PIL import Image
from transformers import AutoProcessor, Qwen3_5ForConditionalGeneration


from .jev_decision import DEFAULT_THRESHOLD, OPTIONS, probability_threshold, select_status


DEVICE = "cuda:0"
DTYPE = torch.bfloat16


class JevVision:
    def __init__(self, weights: Path, *, threshold=DEFAULT_THRESHOLD):
        self.threshold = probability_threshold(threshold)
        if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
            raise RuntimeError("Jev-Vision requires a CUDA GPU with BF16 support.")
        self.processor = AutoProcessor.from_pretrained(weights, local_files_only=True)
        self.model = Qwen3_5ForConditionalGeneration.from_pretrained(
            weights, dtype=DTYPE, local_files_only=True, attn_implementation="sdpa",
        ).to(DEVICE).eval()
        tokens = [self.processor.tokenizer.encode(letter, add_special_tokens=False) for letter in OPTIONS]
        if any(len(token) != 1 for token in tokens):
            raise RuntimeError("Each Jev choice label must be encoded as exactly one token.")
        self.label_ids = [token[0] for token in tokens]
        self.inference_lock = Lock()

    def decide(self, images, *, task, success_condition, image_labels):
        if len(images) != 4 or len(image_labels) != 4:
            raise ValueError("Jev judgment requires four images and four corresponding labels.")
        context = {
            "task": task,
            "success_condition": success_condition,
            "images_in_order": image_labels,
        }
        alternatives = "\n".join(f"{letter}. {meaning}" for letter, (_, meaning) in OPTIONS.items())
        image_slots = "<|vision_start|><|image_pad|><|vision_end|>" * len(images)
        prompt = (
            "<|im_start|>system\nUse the image and context as evidence. Choose the best listed "
            "answer. Respond with the option letter only.<|im_end|>\n"
            f"<|im_start|>user\n{image_slots}Context: {json.dumps(context, ensure_ascii=False)}\n\n"
            "Question: Comparing the before and after views, what is the final completion status?\n"
            f"{alternatives}\nAnswer with one option letter only.<|im_end|>\n"
            "<|im_start|>assistant\n<think>\n\n</think>\n\nAnswer:\n"
        )
        with self.inference_lock:
            inputs = self.processor(text=[prompt], images=images, return_tensors="pt").to(DEVICE)
            with torch.inference_mode(), torch.autocast("cuda", dtype=DTYPE):
                logits = self.model(**inputs, use_cache=False, logits_to_keep=1).logits[0, -1].float()
            option_logits = logits[self.label_ids]
            probabilities = option_logits.softmax(dim=0).tolist()
            answer_mass = (option_logits.logsumexp(dim=0) - logits.logsumexp(dim=0)).exp().item()
        if not isfinite(answer_mass) or not all(map(isfinite, probabilities)):
            raise RuntimeError("Jev-Vision returned non-finite decision scores.")
        scores = {status: score for (status, _), score in zip(OPTIONS.values(), probabilities)}
        return {
            "status": select_status(scores, self.threshold),
            "threshold": self.threshold,
            "probabilities": scores,
            "answer_mass": answer_mass,
            "input_tokens": inputs["input_ids"].shape[-1],
            "image_sizes": [image.size for image in images],
        }


def timed_decision(vision, paths, *, task, success_condition, image_labels):
    torch.cuda.synchronize(DEVICE)
    start = perf_counter()
    images = []
    for path in paths:
        with Image.open(path) as source:
            images.append(source.convert("RGB"))
    result = vision.decide(images, task=task, success_condition=success_condition, image_labels=image_labels)
    torch.cuda.synchronize(DEVICE)
    return round((perf_counter() - start) * 1000, 1), result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, required=True, help="Directory containing local model weights.")
    parser.add_argument("--frames", type=Path, nargs=4, required=True,
                        metavar=("BEFORE_FRONT", "BEFORE_WRIST", "AFTER_FRONT", "AFTER_WRIST"))
    parser.add_argument("--wrist", choices=("left", "right"), default="left")
    parser.add_argument("--threshold", type=probability_threshold, default=DEFAULT_THRESHOLD,
                        help="Required Jev probability, exclusive (default: %(default)s).")
    parser.add_argument("--task", required=True, help="Subtask instruction.")
    parser.add_argument("--condition", required=True, help="Subtask success condition.")
    parser.add_argument("--warm-runs", type=int, default=0, help="Additional runs using the loaded model.")
    parser.add_argument("--output", type=Path, help="Also write the JSON report to this file.")
    args = parser.parse_args()
    if args.warm_runs < 0:
        parser.error("--warm-runs must be nonnegative")
    if not args.weights.is_dir():
        parser.error(f"local model directory does not exist: {args.weights}")
    for path in args.frames:
        if not path.is_file():
            parser.error(f"camera frame does not exist: {path}")

    labels = ("before.front", f"before.{args.wrist}_wrist", "after.front", f"after.{args.wrist}_wrist")
    start = perf_counter()
    vision = JevVision(args.weights, threshold=args.threshold)
    torch.cuda.synchronize(DEVICE)
    load_seconds = round(perf_counter() - start, 3)
    context = {"task": args.task, "success_condition": args.condition, "image_labels": labels}
    first_ms, first_result = timed_decision(vision, args.frames, **context)
    report = {
        "device": torch.cuda.get_device_name(DEVICE),
        "torch": torch.__version__,
        "model_load_seconds": load_seconds,
        "frames": dict(zip(labels, map(str, args.frames))),
        "task": args.task,
        "success_condition": args.condition,
        "decision": first_result,
        "first_inference_ms": first_ms,
    }
    if args.warm_runs:
        warm_runs = [timed_decision(vision, args.frames, **context) for _ in range(args.warm_runs)]
        times = [elapsed for elapsed, _ in warm_runs]
        report["warm_inference_ms"] = {
            "median": median(times), "min": min(times), "max": max(times), "samples": times,
        }
        report["warm_statuses"] = [result["status"] for _, result in warm_runs]

    output = json.dumps(report, indent=2)
    if args.output is not None:
        args.output.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
