# Architecture Review (In-Place Redeploy — `vertex_agent_engine_inplace_update`) — `gov-procurement-isv-radar`

- **Repositório da Aplicação**: `gemini-enterprise-sdlc-org/gov-procurement-isv-radar` (`main` 100% intocada até merge da Code PR)
- **Alvo de Deploy**: **In-Place Redeploy** (`vertex_agent_engine_inplace_update`)
- **Reaper Policy**: **`protect_inplace`** (`teardown_mode: protect_inplace_no_destroy` — recursos existentes protegidos contra autodestruição)
- **Code PR (Evolução)**: [Code PR](https://github.com/gemini-enterprise-sdlc-org/gov-procurement-isv-radar/pull/1) (`feat/google-workspace-native-mcp`)
- **Branch & Tag Pinadas**: `feat/google-workspace-native-mcp` / **`GCP_DEPLOYED_VERSION`** (`86da4cc0e6d59cae135da263d0530affa14a6980`)
- **Comparativo contra `main` (`ahead / behind`)**: [`1 commit(s) ahead`, `0 commit(s) behind` `main`](https://github.com/gemini-enterprise-sdlc-org/gov-procurement-isv-radar/compare/main...GCP_DEPLOYED_VERSION)
- **Stacks Detectadas**: `docker, google-adk, mcp-servers, python, python-fastapi`
- **Observabilidade SRE & Alertas**: SLO Disponibilidade `99.5%`, Latência P95 `1500 ms`, Alertas para `ernanimartins@google.com`
- **Nota de Evolução**: `Redeploy in-place final do Vertex AI Agent Engine 5308590847850184704 (us-central1) a partir do PR #1 completo na branch feat/google-workspace-native-mcp pinado no commit SHA 86da4cc0e6d59cae135da263d0530affa14a6980 e tag GCP_DEPLOYED_VERSION, preservando IAM/IAP, servidores MCP companion (gov-pncp-lexml-mcp e gov-sow-validator-mcp em southamerica-east1) e política reaper_policy=protect_inplace.`

## 1. Inventário GCP Existente (Descoberta Live — `preserve_iam_and_iap=True`)

- **Vertex AI Agent Engine ID**: `5308590847850184704`
- **Reasoning Engine Resource**: `projects/270170641495/locations/us-central1/reasoningEngines/5308590847850184704`
- **Região Principal**: `us-central1`
- **Cloud Run Service Principal**: `-` (`us-central1`)
- **Companion Cloud Run MCP Services**:
  - `gov-sow-validator-mcp` (`southamerica-east1`) — `mcp_servers/sow_validator_mcp` — https://gov-sow-validator-mcp-i4phrsxfrq-rj.a.run.app
  - `gov-pncp-lexml-mcp` (`southamerica-east1`) — `mcp_servers/pncp_lexml_mcp` — https://gov-pncp-lexml-mcp-i4phrsxfrq-rj.a.run.app
- **Preservação IAM / IAP**: `True` (nenhuma permissão IAM, OAuth client ou configuração IAP existente será removida ou substituída)

## 2. Evidências de Evolução no Sandbox & Segurança

- **Arquivos Alterados (11)**: `agents-cli-manifest.yaml, app/agent.py, app/tools/__init__.py, app/tools/a2ui_canvas_builder.py, app/tools/calculator_parser.py, app/tools/tr_rfp_engine.py, app/tools/workspace_exporter.py, app/tools/workspace_mcp_client.py, tests/unit/test_a2ui_canvas_and_disclaimer.py, tests/unit/test_workspace_mcp_export.py, uv.lock`
- **Testes Automatizados (`tests_passed`)**: `True`
- **Veredito SARIF**: `pass`
- **Skills Aplicadas**: `ge-native-workspace-mcp, sdlc-secure-code-and-anti-slop, adk-agent-builder, sdlc-security-anti-slop, adk-polyglot-a2a-mcp, polyglot-backends-enterprise, google-cloud-waf-security, adk-architecture`
- **Regra de Aprovação Humana**: Comente **`LGTM ttl=indefinido`** na PR de aprovação para executar o redeploy in-place preservando o ambiente ativo.
