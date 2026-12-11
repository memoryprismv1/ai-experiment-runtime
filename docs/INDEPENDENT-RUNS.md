# Independent Q-Batch runs

AI Experiment Runtime provides a separate execution mode for experiments whose conditions must be run independently rather than as matched A/B pairs.

After installing the package, invoke:

```bash
aier-independent --spec experiment.json --output ./private-results/run-001 --qbatch-path .vendor/q-batch-of-evidence
```

The controller expands `tasks × conditions × trials_per_task` into a flat schedule and shuffles it using the declared or generated seed. Each scheduled item receives a fresh workspace and a separate Q-Batch run directory. The canonical `TestingLogger` captures the exact model request and response as hashed artifacts. The controller invokes Q-Batch `validate_run` immediately after each run and stops before the next model request if setup fails, evidence validation fails, the provider call fails, or the response is empty/truncated/otherwise lacks a normal `stop` finish reason.

It never invokes `validate_pair`, creates matched-pair reports, blinds the conditions, or scores response quality. The current experiment schema still represents two conditions as A and B because that is the runtime's current condition model and the Q-Batch manifest contract. In this mode the labels are identifiers only; they do not create a pair or imply paired analysis.

When present, `metadata.qbatch_commit` is checked against the actual Q-Batch checkout before output creation. `AI_RUNTIME_MODEL_DIGEST` and `AI_RUNTIME_COMMIT` are recorded in each run manifest. The controller also preserves the exact experiment JSON, condition map, shuffled execution plan, and top-level run manifest.

A Q-Batch PASS establishes evidence integrity and event sequencing, not answer correctness or intervention efficacy. Scoring and comparison remain offline against a predeclared rubric.
