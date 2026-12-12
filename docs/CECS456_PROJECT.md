# CECS 456 final project: the M2 place picker

Nicholas Nojiri, CECS 456 Machine Learning, Fall 2026 (Project 7, individual).

**Task:** given a social-media reel (caption, location tag, poster, speech, on-screen text), pick
the real place it is about, or "no venue". **Main model (M2):** a fine-tuned multilingual
cross-encoder (`cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`) that scores each candidate name
against the reel's context. Compared with a naive baseline, the hand-written rule parser, a BiLSTM
tagger, a fine-tuned DistilBERT tagger and a zero-shot local LLM.

| | Rules | M2 v5 | McNemar p |
|---|---|---|---|
| Dev, 271 reels | 62.0% | 74.2% | 3e-7 |
| **Test, 157 reels with a venue (read once)** | **56.7%** | **66.2%** | **0.0015** |

Full write-ups: [results/2026-10-22-ml-project.md](results/2026-10-22-ml-project.md) (method),
[results/2026-10-27-evaluation-report.html](results/2026-10-27-evaluation-report.html) (dev results),
[results/TEST_LEDGER.md](results/TEST_LEDGER.md) (the test read).

## 1. Install (Python 3.11+)

```bash
git clone https://github.com/NickNojiri/SocialAgent-Team10 && cd SocialAgent-Team10
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-ingestion.txt
pip install "torch>=2.2" "transformers>=4.40"   # the ML models need these; they're optional for the bot
```

A GPU is optional. Training M2 takes about 20 min on a GPU and about 1 h on a laptop CPU;
scoring is about 0.2 s per reel on CPU.

## 2. Get the data and the trained model

- **Labels and splits are in git:** `fixtures/labels.jsonl` (gold labels) and
  `fixtures/splits.json` (frozen train/dev/test split, grouped by creator).
- **Not in git** (they hold scraped post text, and the model is 465 MB): the prepared inputs
  under `data/experiments/` (speech/OCR `*_av.jsonl`, `accounts.jsonl`), the silver burner labels,
  and the trained model `data/models/reranker_v5_tune_e5_frac1.0/`.
  **Download:** `<LINK TO data.zip>`. Unzip it at the repo root so the folders land in `data/`.

## 3. Reproduce the numbers

```bash
# Rules vs rules + M2 on dev, with the saved model (minutes)
python -m src.ingestion.pipeline.place_picker --model data/models/reranker_v5_tune_e5_frac1.0 --split dev

# Retrain M2 from scratch (the final setting; seeds 14 and 15 confirm it)
python experiments/burner_study/ml_reranker.py --clean --parser-pick --recipe-cue --dev-plus --epochs 5 --seed 13 --tag v5_tune_e5

# Baselines and the other models
python experiments/burner_study/b0_naive.py          # B0 naive
python -m src.ingestion.eval --offline --split dev   # B1 rule parser
python experiments/burner_study/b2_rnn.py            # B2 BiLSTM tagger
python experiments/burner_study/finetune_tagger.py   # M1 DistilBERT tagger
python experiments/burner_study/b3_ollama.py         # B3 zero-shot LLM (needs Ollama + llama3.1:8b)
python experiments/burner_study/compare_models.py    # side-by-side table, Wilson CIs, McNemar
```

**The held-out test split** was read once for the report with
`experiments/burner_study/final_test_read.py`. Running it again works, but every run is appended
to `docs/results/TEST_LEDGER.md`, because the test split is meant to be read only for reporting.

## Where the code is

| What | File |
|---|---|
| M2 trainer (candidates, loss, AdamW, early stopping) | `experiments/burner_study/ml_reranker.py` |
| M2 in the product | `src/ingestion/pipeline/place_picker.py` |
| Rule parser (B1) | `src/ingestion/pipeline/normalizer.py` |
| Metrics, splits, McNemar, test ledger | `src/ingestion/eval.py` |
| Input cleaning and audit | `experiments/burner_study/clean_inputs.py`, `input_audit.py` |
