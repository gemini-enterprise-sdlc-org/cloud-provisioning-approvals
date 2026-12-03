# Solicitação Formal de Aprovação de Provisionamento Cloud (`gov-procurement-isv-radar`)

> **ATENÇÃO APROVADOR HUMANO (GOVERNANÇA EA/PE & FINOPS)**:
> Para liberar o deploy via `.github/workflows/provision-approved-workload.yml` (**Keyless OIDC WIF**
> com `sdlc-provisioner-sa@ernani-demo-argolis.iam.gserviceaccount.com` em `ernani-demo-argolis`), **comente na PR `LGTM` + definição explícita de TTL**
> (ex.: `LGTM ttl=indefinido` para In-Place Redeploy, ou `LGTM ttl=7d`, `LGTM ttl=4h`, opcionalmente `budget=200`) **ANTES de fazer o Merge**.
> Sem comentário humano de `LGTM` + TTL (finito ou indefinido), o bot bloqueia o provisionamento.

> [!IMPORTANT]
> **IN-PLACE REDEPLOY (`vertex_agent_engine_inplace_update`) — Reaper Policy: `protect_inplace`**
> - **Code PR**: [Code PR (`feat/google-workspace-native-mcp`)](https://github.com/gemini-enterprise-sdlc-org/gov-procurement-isv-radar/pull/1)
> - **Recursos Preservados (`preserve_iam_and_iap=True`)**: Vertex AI Agent Engine: `projects/270170641495/locations/us-central1/reasoningEngines/5308590847850184704` | Companion MCP Cloud Run: `gov-sow-validator-mcp` (`southamerica-east1`), `gov-pncp-lexml-mcp` (`southamerica-east1`)
> - **Aprovação Recomendada**: Comente **`LGTM ttl=indefinido`** na PR antes do merge para atualizar o ambiente existente in-place sem destruição automática pelo reaper.

## 1. Parâmetros de Governança, Alvo de Deploy, Borda GCLB `.nip.io`, Banco Compartilhado, SRE & Trava SHA

| Parâmetro de Governança | Valor / Status | Regra de Execução |
| :--- | :--- | :--- |
| **Workload Slug** | `gov-procurement-isv-radar` | Identificador isolado de workload e governança |
| **Modo de Deploy / Alvo** | **In-Place Redeploy** (`vertex_agent_engine_inplace_update`) | Vertex AI Agent Engine: `projects/270170641495/locations/us-central1/reasoningEngines/5308590847850184704` | Companion MCP Cloud Run: `gov-sow-validator-mcp` (`southamerica-east1`), `gov-pncp-lexml-mcp` (`southamerica-east1`) |
| **Code PR (Evolução de Código)** | [Code PR (`feat/google-workspace-native-mcp`)](https://github.com/gemini-enterprise-sdlc-org/gov-procurement-isv-radar/pull/1) | Revisão de código desacoplada da aprovação de deploy |
| **Reaper Policy** | `protect_inplace` | `protect_inplace` impede destruição automática de recursos existentes |
| **Repositório da Aplicação** | `gemini-enterprise-sdlc-org/gov-procurement-isv-radar` | Branch `main` preservada 100% intocada |
| **Branch & Tag de Deploy** | `feat/google-workspace-native-mcp` / **`GCP_DEPLOYED_VERSION`** | Checkout estrito na tag `GCP_DEPLOYED_VERSION` |
| **Trava SHA Anti-Tampering** | `86da4cc0e6d59cae135da263d0530affa14a6980` | Abortará o deploy se `GCP_DEPLOYED_VERSION` divergir deste SHA |
| **Diff vs `main` (`ahead/behind`)** | [`1 ahead` / `0 behind` `main`](https://github.com/gemini-enterprise-sdlc-org/gov-procurement-isv-radar/compare/main...GCP_DEPLOYED_VERSION) | Visibilidade integral das alterações do Agente contra `main` |
| **GCLB HTTPS + Redirect 301 (`.nip.io`)** | Não aplicável (In-Place Redeploy preserva endpoints/IAP existentes) | Preserva IAM e IAP existentes |
| **Pub/Sub Isolado & Serverless** | Preservado conforme topologia atual | Sem alteração destrutiva de mensageria |
| **Banco Singleton (`database_type`)** | Stateless (`none`) | Rateio proporcional pro-rata por fatia horária/diária + DMVs |
| **Cache Redis / Valkey Compartilhado** | Não requerido nesta carga | Zero colisão de chaves entre aplicações |
| **Observabilidade SRE & SLOs** | Disponibilidade >= `99.5%` / Latência P95 <= `1500 ms` | Dashboard de Troubleshooting + SLOs + Alertas via Terraform |
| **E-mail(s) de Alerta Monitoring** | `ernanimartins@google.com` | Canais `google_monitoring_notification_channel` provisionados |
| **Custo Estimado (Diário / Mensal)** | **R$ 6.38/dia** (~**R$ 191.40/mês**) | Inclui dedicado + rateio proporcional dos recursos compartilhados |
| **Teto de Custo (`budget_brl`, opcional)** | **Opcional / Não definido pelo solicitante** (aprovador pode definir `budget=<valor>` no comentário de `LGTM`) | Quando definido, o reaper desprovisiona automaticamente ao atingir 100% do acumulado (somente `ephemeral_sandbox`) |
| **Tempo de Vida (`ttl`, decisão do aprovador)** | **`indefinido`** (sem expiração por TTL; requer confirmação explícita do aprovador com `LGTM ttl=indefinido`) | Obrigatório no comentário de `LGTM` do aprovador (`LGTM ttl=indefinido` ou `ttl=<duração>`) |
| **Modo de Descomissionamento** | `protect_inplace_no_destroy` | **`protect_inplace_no_destroy`** (Reaper Policy: **`protect_inplace`** — NUNCA destrói o Agent Engine, Cloud Run, IAM ou IAP pré-existentes) |
| **Veredito Gatekeeper SARIF** | `PASS` | OWASP Top 10 + 5 Regras de Segurança IA/LGPD |
| **Solicitante** | `admin@ernanimartins.altostrat.com` | Registrado em `2026-12-03T23:49:09Z` |

## 2. Estimativa de Custo Diário e Mensal (Portfólio `active-leases` + Rateio Pro-Rata & DMVs)

| Workload (`slug`) | Status | Banco / Cache | Dedicado (R$/dia) | Rateio Compartilhado (R$/dia) | Total Diário (R$/dia) | Projeção Mensal (R$/mês) | Teto (`budget_brl`) |
| :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| `gov-procurement-isv-radar` | **NOVO (PR)** | `none` | R$ 1.74 | R$ 4.64 | **R$ 6.38** | **R$ 191.40** | Opcional / Aprovador |
| **TOTAL PORTFÓLIO (1 workloads)** | — | Recursos consolidados | — | — | **R$ 6.38/dia** | **R$ 191.40/mês** | Rateio pro-rata + DMVs |

> **Regra de Rateio Justo**: Rateio temporal pro-rata (fatia horária/diária dividida apenas entre slugs ativos naquele período; novo slug entrando no meio do mês nunca herda custo de dias anteriores) ponderado por DMVs/catálogos (pg_stat_database/pg_database_size, performance_schema, sys.dm_exec_query_stats/sys.master_files, Redis/Valkey INFO keyspace/MEMORY USAGE).

## 3. Justificativa Executiva / Negócio

Fechamento completo do PR #1 (feat/google-workspace-native-mcp) com integração 100% nativa Google Workspace MCP (Docs, Sheets 5 abas com =SUM/=COUNTIF/=HYPERLINK, Slides 16:9 8 slides), wiring em app/tools/__init__.py, app/agent.py e Canvas A2UI v0.9 (app/tools/a2ui_canvas_builder.py), suíte TDD em tests/unit/test_workspace_mcp_export.py passando junto dos 33 testes anteriores e SARIF PASS, para redeploy in-place protegido contra teardown automático pelo reaper no Vertex AI Agent Engine 5308590847850184704.

## 4. Modelos de LLM em Execução por Agente (Transparência EA/PE)

| Agente | Papel Executivo EA/PE | Modelo LLM Principal | Motor Especializado / Complementar |
|---|---|---|---|
| **Orquestrador Central EA/PE** (`sdlc_factory`) | Coordenação Zero-Trust & Roteamento A2A | `gemini-4-neon` | RBAC Fail-Closed + Callback Multimodal de Anexos |
| **Agente de Requisitos** (`prd_discovery_agent`) | Descoberta e requisitos | `gemini-4-neon` | Síntese estruturada PRD/Spec: gemini-4-neon |
| **Agente de Arquitetura** (`gcp_fabric_architect_agent`) | Arquiteto GCP | `gemini-4-neon` | Diagramas 4K: gemini-3.1-flash-image (fallback: gemini-2.5-flash-image) |
| **Agente de Compliance** (`github_iac_publisher_agent`) | Raio-X dos sistemas atuais | `gemini-4-neon` | Calibrated Decision Gate: gemini-decision-1 |
| **Agente de Implementação** (`antigravity_fullstack_factory_agent`) | Fábrica de aplicações | `gemini-4-neon` | Síntese Full-Stack & Evolução Day-2: gemini-4-neon |
| **Agente de Segurança** (`security_anti_slop_agent`) | Inspetor de segurança | `gemini-4-neon` | Scanners determinísticos AST/SARIF (Semgrep OSS + Trivy OSS) |


## 5. Como Aprovar ou Rejeitar (Bot de Governança)

- **Para Aprovar In-Place Redeploy / Sem Expiração por TTL**: Comente na PR `LGTM ttl=indefinido` (ou `LGTM ttl=none`) e faça **Merge Pull Request** para `main`.
- **Para Aprovar com Prazo Finito (Sandbox)**: Comente na PR `LGTM ttl=7d` (ou `LGTM ttl=4h`, `LGTM ttl=15d`; opcionalmente `budget=200`) e faça **Merge Pull Request** para `main`.
- **URLs após deploy**: As URLs e metadados atualizados (Agent Engine / Cloud Run In-Place) serão publicados em `active-leases/gov-procurement-isv-radar.json`.
- **Para Rejeitar**: Feche o PR sem merge (ou altere `approval_status` para `"REJECTED"`).
