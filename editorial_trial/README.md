# AI Macro Read trial — v3.0.9.18

This is a temporary, explicitly invoked parallel editorial circuit. The normal Streamlit Read, scheduled worker, publication logic, existing source approval policy, news display limits, and data acquisition schedule still use the previous architecture. The trial has no publication command. It shares transport, structured response components, source grounding and the original acceptance safeguards rather than duplicating them.

## Bounded generation architecture (read-trial-1.2)

The previous trial used unrestricted extra-high reasoning. This version requests **medium** reasoning and caps total output (hidden reasoning plus structured text) at **10,000 tokens**, or the lower existing configured limit. No automatic retry or escalation. An incomplete response is recorded as an unsuccessful trial, not silently regenerated. The same model is retained. Actual reasoning and cached-input counts are captured when reported by the API.

The Macro Read is the primary editorial product and appears first in the structured response schema. News is placed first in the briefing; the full current fact/news set and measurement boundaries remain available. Short fact/event references reduce repeated identifiers on the wire, and are restored to the original evidence IDs before the unchanged trial validator. Prior domain prose is retained for eligible updates, while only the prior Macro headline is sent to avoid anchoring on its wording. The original full prior publication remains archived in the prepared evidence. The rewritten prompt prioritizes editorial selection, independently significant news, and concise natural prose; secondary observations belong in domain Reads. There is no mandatory news quota. The previous podcast exclusion remains in effect. No history expansion or new grounding policy.

Use a fresh trial directory. Previous versions' prepared packets are not executable. This is deliberately a different request architecture, not a one-variable editorial comparison. It bounds expenditure but does not guarantee a completed response or better writing. No automatic retries or further trial required if the result is unsatisfactory.

## Prepare the controlled comparison (no duplicate baseline API request)

Run from the application directory after installing the replacement ZIP:

```bash
python helpers/run_editorial_trial.py prepare --output-dir ../ai_macro_read_trial_04
```

The default baseline is the latest archived attempt containing a structured editorial response, its exact evidence packets, briefing and prior prose. That can be a rejected draft; `summary.json` and `comparison.html` identify its status. To choose a different baseline, pass `--attempt openai_artifacts/attempts/<filename>.json`.

The offline preparation uses the retained qualified registry, filters retrieval and event dates to the archived attempt, and uses the matching historical grounding version when the retained refresh manifest establishes it. It includes original briefing rows if they are no longer recoverable from the current-state registry; these are explicitly labelled historical briefing evidence. A current-state registry cannot fully reconstruct older news discovery pools after intervening overwrites. Review `original_briefing_only_events` and `baseline_news_not_in_trial` in the summary.

Inspect `summary.json` and `comparison.html` before paying for a new request. `candidate_metadata_comparison.csv` compares archived actual qualification/rank with the trial's headline-only evaluation; original discovery descriptions were not stored. A promoted metadata row is a candidate for source grounding, **not a verified new event**. `news_selection_comparison.csv` identifies the full grounded pool, deduplication, ranking and original briefing membership.

When you approve one trial generation:

```bash
python helpers/run_editorial_trial.py generate --output-dir ../ai_macro_read_trial_04 --execute
```

This uses the existing OpenAI key configuration and archived requested model, medium reasoning, and the bounded output limit described above. The already archived original response is reused, so no second baseline request is made. `request_started.json` reserves one submission per trial directory (including failed submissions). There is no automatic retry or automatic production publication. Polling retrieves the same response ID. The trial is an explicit owner-operated call, like the existing manual preview, not a scheduled worker budget reservation. Actual usage and validation are recorded in `trial_result.json` and `summary.json`. A validation rejection is still a useful draft for evaluation. The code does not attempt to present it as published. Open `comparison.html` in your browser.

## Isolated live-news trial

To test discovery, nomination and source grounding, not just retained-news replay:

```bash
python helpers/run_editorial_trial.py prepare --live-news --output-dir ../ai_macro_read_trial_live
```

This explicitly runs the shared news discovery transport with the trial selection policy. It copies the retained registry to the trial directory and writes its own candidate audit and refresh manifest. It never replaces the production registry. The current provider configuration, source-grounding requirements, recency rules, lookback windows and existing article retrieval budgets are unchanged. The trial retains every successfully grounded, deduplicated event rather than selecting only 10–15 for the registry. It has no editorial per-domain or global news ceiling. Unverified discovery leads are not sent to the writer. If no providers succeed, the shared acquisition engine reports failure. If only some providers succeed, inspect the manifest; partial discovery is not proof of complete coverage.

The fact snapshot is still the archived baseline's measured evidence; live news is as of the local current date. Both dates are visible. For a controlled same-day acquisition comparison, run this after a normal fresh-data generation and select that attempt. If the dates differ, this is a broader trial, not a strictly matched acquisition comparison. Review and run `generate --execute` in the same directory if desired. Each trial requires a new directory; no automatic repetitions.

## Evaluation

Compare the actual human-readable Macro and domain drafts, not just validator status. Check significant omitted or included stories against original evidence; event status and proportionality; treatment of advocacy and speculative claims; meaningful cross-domain connections; readability and length; and actual API input/output tokens. No new editorial quality score or speed threshold is imposed. The validator is deliberately narrow: exact labeled metric-value association, common unit equivalence, existing scoped percentage language, explicitly named two-metric percentage-point differences, and supported cross-domain references. It is not a general semantic fact checker. Existing deterministic percentage repair can operate without a new request.

The provisional ranking gives bounded preference to identifiable capital, industrial, policy and commercial developments instead of cumulative topical keywords. It is a nomination heuristic, not a final determination of economic significance. Existing source floors are inherited, including the old explicit AP/Fox/MSNBC exclusions and NYT manual-review status; changing those previously configured exclusions is a separate owner decision. The model is instructed to judge individual claims on their merits. No new political, ideological or ESG blacklist is introduced.

## Cleanup contract

New isolated files: `editorial_trial/` (package and this README), `helpers/run_editorial_trial.py`, `helpers/editorial_trial_smoke_test.py`. Small opt-in seams in `loaders/current_context_discovery.py`, `loaders/current_context_registry.py`, `analytics/read_generation.py`, `analytics/read_validation.py`; one acceptance-suite registration and the app version increment. No automatic import by production publisher. All trial output directories must be outside the application tree.

If the trial is discarded, delete the trial package and two helpers, remove its acceptance registration, revert the opt-in seams, and advance the app version. If accepted, integrate the winning briefing, prompt, validation, discovery and publication path, then remove the obsolete capped briefing, ranking/selection path and temporary trial-only seams/helpers that are no longer needed. Keep useful regression cases, not parallel abandoned implementations. Perform that consolidation only after owner evaluation and explicit approval. A trial result is never directly promoted by this package.

## Tests

```bash
python helpers/data_pipeline_acceptance_test.py --suite editorial_trial_smoke_test --suite current_context_deterministic_nlg_smoke_test --suite editorial_budget_smoke_test --suite editorial_pipeline_smoke_test
```

All suites are offline and the OpenAI response is a fixture. No paid request is performed by tests. Full production and live model validation remain separate from this experimental release.
