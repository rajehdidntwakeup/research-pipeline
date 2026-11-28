# Pros & Cons — Autonomous Science/Research Pipeline (`rp`)

One-line: local-first research pipeline on an LLM provider layer — ingest → hypothesize (bounded subagents) → experiment (sandboxed, replicated) → synthesize → verify. Companion to `PROMPT.md` in this directory.

---

## Pros

### Technical
- Rides the strongest documented axis of GPT-6.2 Astra: Terminal-Bench-Science 0.1 at 77.1% (+9 over GPT-6 Astra), Vals Science Index 68.4% (first of 27), GPQA Diamond 97%. Building where the frontier model leads means the highest quality ceiling, least fighting the tool.
- Verification-first design produces outputs more rigorous than the median human paper: pass^5 replication with variance tables, deterministic recompute of every numeric claim, page-level citation gates, obstacle-ledger audits. Benchmarks grade models this way; almost no researcher grades their own work this way.
- Model-agnostic by construction (`PROMPT.md` §2.5): provider descriptor plus per-stage routing chains. Model churn — GPT-6.3, GPT-7, whatever — is a config change, not a rewrite.
- The deterministic spine runs on any provider or none: parsing, token accounting, overlap checks, consensus math, ledger audits need zero LLM.
- Resumable by design: SQLite state plus stage checkpoints; crashed runs continue instead of restarting.
- Compounding asset: the obstacle ledger and verifier templates accumulate process knowledge across runs. Run 50 makes run 51 faster, not just older.

### Economic (under the real access model)
- Zero marginal runtime cost. The default work runs on a local LLM; the expensive reliability loops (pass^5, 8-attempt replication) are free on owned hardware. The costly part — building the tool — was banked for free at build time with unlimited Codex + Astra.
- No runtime dependency on API keys, pricing, rate limits, or beta availability. Astra becomes a deliberate, ledger-capped premium polish step instead of a dependency.
- Data sovereignty: corpus, drafts, and unpublished data never leave the machine. No vendor sees the research before publication.

### Fit
- Seminar paper: the literature-review profile maps directly to the game-based-learning-in-nursing topic. The pipeline produces exactly what a scientific-writing course grades — claims with page-level citations, gap analysis, and a variance appendix.
- Clinical credibility: Astra's HealthBench Pro state of the art and the nursing-education corpus put the demo inside the actual field of study.
- Portfolio: state machines, checkpointing, Docker sandboxing, provider abstraction, failure-injection tests — TEVS-flavored distributed-systems engineering with a working demo.

## Cons

### Real risks
- **Local quality ceiling.** Zero-Astra runs lean on small local models for decomposition and experiment code. Template slot-filling bounds what the pipeline can discover: free-form hypothesis generation degrades to what the templates anticipated. Expect visibly weaker synthesis prose. Mitigated by routing and `replication_n_local`, not eliminated.
- **Replication costs wall-clock.** Eight attempts times N experiments times 45-minute caps on one consumer PC is hours per run. Local inference is slow; throughput is bounded by owned compute, not by tokens.
- **pass^5 catches flakiness, not bias.** All attempts share the same model, the same priors, the same corpus. A systematically wrong conclusion replicates confidently. Reproducible is not correct, and the pipeline must never be sold as truth.
- **Verification is the hard 80%.** Blocker omission is documented Astra behavior, and small local models self-report worse. The audit layer — transcript reconciliation, mechanical obstacle detection — is where most of the engineering effort lands.
- **Indirect value realization.** No revenue path near-term. Returns are academic output, tooling ownership, and skill. Real, but not cash this quarter.
- **Maintenance treadmill.** Model releases arrive roughly every two months (GPT-6.2 Astra landed two months after GPT-6 Astra); benchmarks and beta schemas move with them. The brief pins behavior, but provider code needs upkeep.
- **Scope sprawl.** A generic research pipeline invites unbounded ambition. The literature-review profile is the bounded wedge; the generic vision is a v2 problem, and the discipline to keep it that way is a real cost.

### Managed — countermeasures already specified in PROMPT.md
- Long-task drift → 45-minute subagent caps plus per-attempt checkpoints (§4.3).
- Background jobs stuck in `queued` (documented Sept 2026 bug) → hard poll timeout, cancel, single resubmit (§6).
- Multi-agent beta schema churn → manual orchestration mode is feature-complete (§2).
- Token-budget overrun → budget ledger degrades stages instead of failing the run (§2.5).

## Net assessment

Build it if the goal is the seminar-paper artifact, a compounding research asset, and rare verification-layer skills. Skip it if the goal is revenue this quarter — that is what the document factory is for. Its cons are engineering costs and honesty requirements, not fatal flaws, and its pros get stronger as frontier API access gets scarcer.
