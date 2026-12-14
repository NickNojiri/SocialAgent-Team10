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
pip install -r requirements.txt -r requirements-ingestion.txt -r requirements-cecs456.txt
```

A GPU is optional. Training M2 takes about 20 min on a GPU and about 1 h on a laptop CPU;
scoring is about 0.2 s per reel on CPU.

## 2. Get the data and the trained model

- **Labels and splits are in git:** `fixtures/labels.jsonl` (gold labels) and
  `fixtures/splits.json` (frozen train/dev/test split). Train and dev share no creators. Test is
  older and was split by URL: 35 of its 157 venue reels are from 24 creators M2 also trained on
  (no reel is in both).
- **The trained model** (a 398 MB zip, too big for git) is all the demo and the dev evaluation need.
  **Download:** https://github.com/NickNojiri/SocialAgent-Team10/releases/download/cecs456-m2-v5/model.zip
  Unzip it at the repo root so it lands in
  `data/models/reranker_v5_tune_e5_frac1.0/`.
- **The retraining inputs (`data.zip`) are not public.** They hold scraped post text and public
  profile details of real accounts: the prepared inputs under `data/experiments/` (speech/OCR
  `*_av.jsonl`, `accounts.jsonl`), the silver burner labels, `fixtures/labels.inbox.jsonl` and the
  places index. Only the M2 retraining and baseline scripts in section 4 use them. **Instructor:**
  ask Nicholas and he will share them with you directly.

Then check that everything is in place. It lists each file, and for anything missing, where it
goes and where to get it:

```bash
python scripts/cecs456_check.py
```

## 3. Demo (CPU, under a minute)

```bash
python scripts/cecs456_demo.py
```

For five fixed dev reels it prints the start of the caption, the rule parser's venue, M2's venue
and the gold venue: two reels M2 fixes, two both get right, and one M2 gets wrong.

## 4. Reproduce the numbers

```bash
# Rules vs rules + M2 on dev, with the saved model (about 30 s on CPU)
python -m src.ingestion.pipeline.place_picker --model data/models/reranker_v5_tune_e5_frac1.0 --split dev
# prints: dev: 94 reels with a venue label
#           rules alone   69/94 (73.4%)
#           rules + M2    71/94 (75.5%)   McNemar p=0.754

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

**Two different dev numbers, on purpose.** The 62.0% / 74.2% dev row in the table is
`ml_reranker.py`'s own score on all 271 dev reels (including reels with no venue), with the
prepared inputs from `data/experiments/`; it is what the model was chosen on, and it needs
`data.zip`. It is seed 13, the published model; seeds 14 and 15 score 72.0% and 73.4%. The `place_picker`
command above scores the *product policy* (M2 can replace the rules' pick, "no venue" keeps it)
on only the 94 dev reels that have a venue, from the labels in git alone. The test row uses that
same product policy on the 157 test reels with a venue.

**The held-out test split** was read once for the report with
`experiments/burner_study/final_test_read.py`. Running it again works, but every run is appended
to `docs/results/TEST_LEDGER.md`, because the test split is meant to be read only for reporting.

## Troubleshooting

- **No GPU.** Nothing needs one. The demo, the dev evaluation and the test read run on CPU;
  only retraining is slow without a GPU (about 1 h).
- **Installing torch on Windows.** Use 64-bit Python 3.11–3.13 from python.org (not the
  Microsoft Store build). If `pip install torch` finds no matching version, install the CPU
  build directly: `pip install torch --index-url https://download.pytorch.org/whl/cpu`.
- **`pip install torch` fails with "No such file or directory" on a long `.h` path (Windows).**
  That's Windows' 260-character path limit. Clone into a short folder such as `C:\src\`, or turn
  on long paths (`Set-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem
  LongPathsEnabled 1` as admin, then reopen the terminal), delete `.venv` and reinstall.
- **"M2 model folder not found" or a missing file.** Run `python scripts/cecs456_check.py`;
  it names the missing file and where it goes. The model must end up at
  `data/models/reranker_v5_tune_e5_frac1.0/` (unzip at the repo root, not inside `data/`).
- **SSL errors from pip behind a school or company network.** `pip install truststore` and
  rerun pip with `--use-feature=truststore`.
- **First run is slow.** Loading the 470 MB model takes 10–20 s; after that each reel takes
  about 0.2 s on CPU.

## Where the code is

| What | File |
|---|---|
| M2 trainer (candidates, loss, AdamW, early stopping) | `experiments/burner_study/ml_reranker.py` |
| M2 in the product | `src/ingestion/pipeline/place_picker.py` |
| Rule parser (B1) | `src/ingestion/pipeline/normalizer.py` |
| Metrics, splits, McNemar, test ledger | `src/ingestion/eval.py` |
| Input cleaning and audit | `experiments/burner_study/clean_inputs.py`, `input_audit.py` |
| Setup check and demo | `scripts/cecs456_check.py`, `scripts/cecs456_demo.py` |
