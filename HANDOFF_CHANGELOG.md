# Handoff changelog

## 2026-12-05 · 0.2.0 · Steps 1–4 feature branch
- Origin: public MIT repo `hank3149-hue/metacog-agent-kernel`, baseline `aa450aa05e85c357cd5b541073e2207244669d4d`. Existing Python >=3.10 public API; baseline independently tested 84/84 on Python 3.12.16.
- Step 1: provider-neutral DTOs/protocol in `backends/`; optional OpenAI Responses, Anthropic Messages and loopback Chat Completions. `llm_planner.py` validates untrusted hypotheses with fixed read anchors and existing verification. Kernel and CLI wire it in without changing default offline behavior.
- Step 2: `causal.py` supports SQLite temporal provenance and decay, alongside `MemoryStore`. `scenario.py` simulates bounded speculative paths and supports controlled multi-world comparisons; no automatic causal proof or execution.
- Step 3: `async_dag.py` schedules bounded DAGs and exposes a guarded read-only path. `mcp_bridge.py` uses an approved local stdio process and explicit aliases/schemas. Existing sync API remains independent.
- Step 4: release extras, CI, wheel/sdist validation, examples and updated documentation. Reproduce with `python -m pip install '.[dev,openai,anthropic,compatible,mcp]'`, then `python -m pytest --disable-socket --allow-unix-socket -o addopts='' -q`. Build with `python -m pip install '.[release]'`, `python -m build`, `python -m twine check --strict dist/*`.
- Rollback: use `--backend offline` (default), omit optional DAG/MCP/graph calls, or check out the baseline. Do not delete existing memory files. SQLite graph tables are additive; no historical records are rewritten.
- Verified: offline suites on Python 3.10, 3.11, 3.12 and 3.13 (179 pass / 1 optional MCP module skipped); all-extras suites on 3.10, 3.12 and 3.13 (201 pass, including MCP 1.30 stdio). Build, strict Twine, clean wheel CLI and benchmark passed. No provider API calls or key usage.
- Still unverified: real OpenAI/Anthropic/model responses, live Ollama server and any deployment-specific effects. PyPI was not published.
