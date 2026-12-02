"""以回环接口运行本地决策模型，权重从给定目录加载。"""

import argparse
import importlib.util
import json
import sys
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any


def peak_rss_bytes() -> int | None:
    if sys.platform != "win32":
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return usage if sys.platform == "darwin" else usage * 1024
    return None


def handler(predict: Callable[[dict[str, Any]], dict[str, Any]]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def write_response(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path != "/health":
                self.write_response(404, {})
                return
            self.write_response(200, {"max_rss_bytes": peak_rss_bytes()})

        def do_POST(self) -> None:
            if self.path != "/v1/systemone":
                self.write_response(404, {})
                return
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 24576:
                    raise ValueError("bad request size")
                request = json.loads(self.rfile.read(size))
                if not isinstance(request, dict) or set(request) != {"state", "questions"}:
                    raise ValueError("text-only request expected")
            except (ValueError, TypeError, OSError):
                self.write_response(400, {})
                return
            try:
                self.write_response(200, predict(request))
            except Exception as error:
                print(f"decision_failed {type(error).__name__}", flush=True)
                self.write_response(503, {})

    return Handler


def qwen_predictor(checkpoint: Path, device: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    torch = importlib.import_module("torch")
    transformers = importlib.import_module("transformers")
    tokenizer = transformers.AutoTokenizer.from_pretrained(checkpoint, local_files_only=True)
    model = (
        transformers.AutoModelForCausalLM.from_pretrained(
            checkpoint,
            local_files_only=True,
            torch_dtype=torch.float32 if device == "cpu" else torch.float16,
        )
        .to(device)
        .eval()
    )
    choices = [tokenizer.encode(letter, add_special_tokens=False) for letter in ("A", "B")]
    if any(len(tokens) != 1 for tokens in choices):
        raise ValueError("分类选项须各对应一个 token")
    tokens = [choice[0] for choice in choices]

    def predict(request: dict[str, Any]) -> dict[str, Any]:
        answers = {}
        for name, question in request["questions"].items():
            criteria = question["criteria"]
            keys = list(criteria)
            if len(keys) != 2 or set(keys) != {"yes", "no"}:
                raise ValueError("仅支持二选一")
            messages = [
                {
                    "role": "system",
                    "content": "你负责给旅行助手的消息分类。仅输出正确的选项字母 A 或 B。",
                },
                {
                    "role": "user",
                    "content": f"{question['instructions']}\n消息：{request['state']}\n"
                    f"A. {criteria[keys[0]]}\nB. {criteria[keys[1]]}\n请选择：",
                },
            ]
            prompt = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
            inputs = tokenizer(prompt, return_tensors="pt", add_special_tokens=False).to(device)
            with torch.inference_mode():
                scores = (
                    model(**inputs, use_cache=False).logits[0, -1, tokens].float().softmax(dim=0)
                )
            answers[name] = {
                "type": "choice",
                "probabilities": dict(zip(keys, scores.tolist(), strict=True)),
            }
        return {"model": "Qwen2.5-1.5B-Instruct", "answers": answers}

    return predict


def intern_predictor(checkpoint: Path, device: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    spec = importlib.util.spec_from_file_location(
        "intern_decision_inference", checkpoint / "inference.py"
    )
    if spec is None or spec.loader is None:
        raise ValueError("checkpoint 缺少官方 inference.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    engine = module.DecisionEngine(
        checkpoint, device=device, attn_implementation="eager", max_length=2048
    )

    def predict(request: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = engine.predict(request)
        return result

    return predict


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("--port", type=int, default=8124)
    parser.add_argument("--device", choices=("mps", "cpu", "cuda"), default="mps")
    parser.add_argument("--qwen", action="store_true", help="使用本地 Qwen2.5-1.5B-Instruct")
    parser.add_argument("--show-memory", action="store_true")
    args = parser.parse_args()
    load_predictor = qwen_predictor if args.qwen else intern_predictor
    predict = load_predictor(args.checkpoint.resolve(), args.device)
    if args.show_memory:
        memory = {"max_rss_bytes": peak_rss_bytes()}
        if args.device == "mps":
            mps = importlib.import_module("torch").mps
            mps.synchronize()
            memory["mps_model_bytes"] = mps.current_allocated_memory()
            memory["mps_driver_bytes"] = mps.driver_allocated_memory()
        print(json.dumps(memory), flush=True)
        return 0
    with HTTPServer(("127.0.0.1", args.port), handler(predict)) as service:
        print(f"ready 127.0.0.1:{args.port} device={args.device}", flush=True)
        service.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
