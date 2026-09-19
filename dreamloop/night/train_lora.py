"""LoRA training (TRL SFTTrainer / DPOTrainer). Needs a GPU machine:
pip install torch transformers peft trl datasets
Usage:
  python -m dreamloop night-train --sft data/sft/xxx.jsonl            # SFT only
  python -m dreamloop night-train --sft ... --dpo data/dpo/xxx.jsonl  # SFT then DPO
  python -m dreamloop night-train --dpo data/dpo/xxx.jsonl            # DPO only
"""
import json, os, time


def train(cfg, sft_path, base_model=None, out_name=None, dpo_path=None,
          lora_r=32, lora_alpha=64, epochs=2, lr=1e-4):
    try:
        import torch  # noqa: F401
        from datasets import load_dataset
        from peft import LoraConfig
        from transformers import AutoModelForCausalLM, AutoTokenizer
        from trl import SFTConfig, SFTTrainer
    except ImportError as e:
        raise SystemExit(f"missing training dependency ({e}). On a GPU machine: "
                         "pip install torch transformers peft trl datasets")

    base_model = base_model or "Qwen/Qwen3-1.7B"
    run = out_name or time.strftime("dream-%Y%m%d-%H%M")
    out_dir = os.path.join(cfg["paths"]["adapters"], run)
    os.makedirs(out_dir, exist_ok=True)
    seed = int(cfg.get("night", {}).get("seed", 42))

    tok = AutoTokenizer.from_pretrained(base_model)
    model = AutoModelForCausalLM.from_pretrained(
        base_model, torch_dtype="auto", device_map="auto")

    # assistant_only_loss needs a chat template with {% generation %} markers; without
    # it, degrade to whole-sequence loss instead of crashing minutes into training
    tmpl = getattr(tok, "chat_template", None) or ""
    use_assistant_only = "{% generation %}" in tmpl
    if sft_path and not use_assistant_only:
        print("warning: chat template has no {% generation %} marker; "
              "assistant_only_loss degrades to whole-sequence loss "
              "(older TRL errors out on this; degrading is the safe side)")

    lora = LoraConfig(r=lora_r, lora_alpha=lora_alpha, lora_dropout=0.05,
                      task_type="CAUSAL_LM")
    common = dict(output_dir=out_dir, per_device_train_batch_size=2,
                  gradient_accumulation_steps=8, num_train_epochs=epochs,
                  learning_rate=lr, logging_steps=10, save_strategy="no",
                  bf16=True, max_length=4096, seed=seed, report_to=[])

    methods = []
    if sft_path:
        ds = load_dataset("json", data_files=sft_path, split="train")
        trainer = SFTTrainer(model=model, args=SFTConfig(**common,
                                                        assistant_only_loss=use_assistant_only),
                             train_dataset=ds, processing_class=tok, peft_config=lora)
        trainer.train()
        methods.append(f"SFT({len(ds)})")
    if dpo_path:
        try:
            from trl import DPOConfig, DPOTrainer
        except ImportError as e:
            raise SystemExit(f"this TRL has no DPOTrainer ({e}); upgrade trl or drop --dpo")
        ds = load_dataset("json", data_files=dpo_path, split="train")
        ds = ds.map(lambda ex: {"prompt": [{"role": "user", "content": ex["prompt"]}],
                                "chosen": [{"role": "assistant", "content": ex["chosen"]}],
                                "rejected": [{"role": "assistant", "content": ex["rejected"]}]},
                    remove_columns=ds.column_names)
        trainer = DPOTrainer(model=model, args=DPOConfig(
            **common, beta=float(cfg.get("night", {}).get("dpo_beta", 0.1))),
            train_dataset=ds, processing_class=tok, peft_config=lora)
        trainer.train()
        methods.append(f"DPO({len(ds)})")

    trainer.save_model(out_dir)

    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"run": run, "base_model": base_model, "sft_path": sft_path,
                   "dpo_path": dpo_path, "method": "+".join(methods),
                   "seed": seed, "assistant_only_loss": use_assistant_only if sft_path else None,
                   "episodes": sum(int(m[m.index("(") + 1:-1]) for m in methods),
                   "status": "candidate", "gate": None,
                   "created": time.time()}, f, indent=2, ensure_ascii=False)
    print(f"adapter saved: {out_dir}  ({'+'.join(methods)}, status=candidate, awaiting gate)")
    return out_dir
