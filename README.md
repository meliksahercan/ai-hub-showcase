# AI Hub (showcase)

AI Hub is a modular "second brain" framework: pluggable modules work on top of a Markdown
knowledge vault, and the same vault and rules are used from Claude Code and Antigravity (agy).
Scheduled modules scan sources and record only findings backed by verbatim quotes
(first modules: scholarships, internships, hackathons).

The full project is private because it holds a personal vault. This repository contains three
self-contained building blocks and their tests. I designed the system and built it by directing
AI coding agents.

## Architecture

Two separate layers use different models on purpose.

```mermaid
flowchart TB
  subgraph Build["Development layer: how it is built"]
    O[Orchestrator session: Claude Code] --> I[Implementer: Sonnet]
    O --> C[Chores: Haiku]
    O --> G[Gate reviewer / debugger: Opus]
    A[agy / OpenCode: rotating harnesses, same rules]
  end
  subgraph Run["Runtime layer: how it runs"]
    S[Sources] --> M[Scheduled modules]
    M --> R[Role router + data gate + quotas]
    R --> F[free: Gemini, Nemotron via OpenRouter and NVIDIA NIM]
    R --> D[cheap / coder: DeepSeek]
    R --> VF[verifier: different model family]
    R --> L[private: local model on Ollama]
    M --> E[Evidence verifier] --> V[(Markdown second brain)]
    V --> W[Dashboard + Telegram bot]
  end
  Build -.shared rules, skills, vault.-> Run
```

### Model roles

Code refers to role aliases, never to vendor names, so a provider can be swapped in one config file.

| Role | Current model | Used for |
|---|---|---|
| `free` | Gemini free tier, open-weight Nemotron (OpenRouter, NVIDIA NIM) | Public data: extraction, classification |
| `cheap`, `coder` | DeepSeek Flash | Paid tier when free is not enough or data must not be used for training |
| `verifier` | Nemotron | Second opinion from a different model family than the producer |
| `orchestrator` | DeepSeek Pro | Last escalation step |
| `private` | Local model via Ollama (`qwen3.5:9b`) | Personal data |
| `embed` | Gemini embedding | Vault search |

- **Fallback:** providers inside a role are tried in order; rate limits and errors move to the next one. The free pool never spills into paid tiers by default.
- **Confidence escalation:** a decision goes to the paid tier only when the free answer is below a threshold.
- **Private work:** if no local node is alive, the job is written to an encrypted queue and runs when the machine is back. Nothing falls through to the cloud by default.

### Agent team

- **Development:** the main session orchestrates; sub-agents implement one work item each in their own git worktree; a reviewer agent gates every phase and can fail it.
- **Runtime workers:** planner, researcher, coder, vault keeper and verifier, with a producer/verifier loop and a per-agent tool permission list.
- **Subscriptions:** Claude and Google AI Pro subscriptions are used only interactively in their own apps. The automated system uses API keys with a monthly budget cap.

Status: the full one-week fallback drill (working without the premium subscription) is planned, not done.

## What is here

| Path | What it does |
|---|---|
| `core/evidence.py` | Drops any finding whose quote does not appear verbatim in the source page. Dates are parsed by code, not by the model. |
| `gateway/router.py` | Routes by role alias across providers with per-minute and per-day quotas. Every request needs a data class; by default personal data only goes to a private (local) node, otherwise it is queued. An opt-in flag (off by default) also allows the paid tier, never the free pool. |
| `harness/permissions.py` | Allow / ask / deny gate for agent tool calls. The rule list has the last word; an optional model can only act in the gray area. |

## Parts of the full system not published here

Module engine, Markdown vault and search, job queue with locks, age encryption for personal
files, web dashboard on Google Cloud Run behind Identity-Aware Proxy, Telegram query bot,
GitHub Actions pipelines triggered by Cloud Scheduler.

Code comments and identifiers for domain data are partly in Turkish.

## Run the tests

```bash
uv run pytest -q
```

---

## Türkçe

AI Hub, Markdown bilgi kasası (second brain) üzerine istenen modüllerin eklenebildiği modüler bir çerçevedir. İki katmanı vardır. **Geliştirme katmanı:** Claude Code ana oturumu orkestratördür, alt ajanlar kod yazar, inceleyici ajan her fazı denetler; agy ve OpenCode aynı kurallarla dönüşümlü kullanılır. **Çalışma katmanı:** modüller rol takma adlarıyla model çağırır: ücretsiz havuz (Gemini, OpenRouter ve NVIDIA üzerinden açık ağırlıklı Nemotron), ucuz ücretli katman (DeepSeek), farklı aileden doğrulayıcı ve kişisel işler için yerel model (Ollama). Yerel düğüm kapalıysa kişisel iş buluta gitmez, şifreli kuyrukta bekler. Bu depo üç yapı taşını ve testlerini gösterir; tam proje kişisel kasa içerdiği için kapalıdır.
