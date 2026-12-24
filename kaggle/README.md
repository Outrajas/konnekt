# Kaggle Autonomous Qwythos-9B Pipeline

Run the heavy ~3,000+ page Qwythos-9B deep scan on **free Kaggle GPU (T4 x2 / P100)** instead of your laptop, even while your PC is asleep.

## Morning Workflow (3 Clicks)

### Step 1: Refresh the unseen corpus bundle on Windows
(Optional if already exported, or run tomorrow morning right after `deep-walk` / `hr-walk` finishes to include newly scraped pages):
```powershell
.\kaggle\prepare_bundle.ps1
```
Output zip: `data\output\kaggle_qwythos_bundle\qwythos_corpus_bundle.zip`

### Step 2: Run on Kaggle
1. Go to **Kaggle -> Datasets -> + New Dataset** (visibility: **Private**), upload `qwythos_corpus_bundle.zip` (or just `unseen_pages.jsonl`). *(Next runs: upload new version to the same dataset.)*
2. Import [`qwythos_kaggle_worker.ipynb`](qwythos_kaggle_worker.ipynb) as a Kaggle Notebook, attach that Dataset via **+ Add Input**.
3. In **Notebook Options (right sidebar)**:
   - **Accelerator:** `GPU T4 x2` (or `GPU P100`)
   - **Internet:** `ON` (needed to pull `Qwythos-9B` from Ollama/HF)
4. Click **Save Version -> Save & Run All (Commit)** (runs headless up to 12h even if you close the tab!) **or Run All** interactively (triggers automatic browser download at completion).

### Step 3: Import & sync everything into `konnekt.db`
Once Kaggle finishes and you download `qwythos_intel_output.zip` into your `Downloads` folder:
```powershell
.\kaggle\import_intel.ps1
```
*(Or pass `--kernel your-username/qwythos-worker` if you have Kaggle API configured, or `.\.venv\Scripts\konnekt.exe kaggle-import --path C:\path\to\qwythos_intel_output.zip`.)*

This automatically:
- Merges & deduplicates findings into `data/output/postprocess_deep_findings.jsonl`
- Updates URL checkpoints in `data/output/postprocess_deep_seen.txt`
- Promotes clean contacts & web emails (`source='qwythos_deep'`) into `person` and `email_candidate` in `data/cache/konnekt.db`
- Updates `site_intelligence.notes`, `discovered_source` spanning hosts, `domain_pattern`, and `data/output/postprocess_knowledge_base.md`
