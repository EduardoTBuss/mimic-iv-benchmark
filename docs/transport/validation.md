# Fechamento técnico de 27/11/2026

**Estado: implementação validada com dados sintéticos. Campanha empírica bloqueada.** O protocolo foi publicado em `1675ef0699482d8eb566423938c955e197131546`. O executor e seus testes foram verificados no commit limpo `4102bfb9fe87ebdf47f91850f285479ba2629ca4`. O congelamento ocorreu após a aquisição informada do MC-MED e antes de qualquer inspeção da coorte externa pela equipe.

| Etapa | Matriz sintética | Matriz empírica |
| --- | --- | --- |
| Projeções, elegibilidade e suporte | Concluída | Bloqueada pela rota e pela projeção Hosp |
| Comparabilidade | Exercitada com caso fabricado e regressão de recusa | Requer auditoria e parecer local vinculado ao recibo |
| Associação por paciente | Concluída | Bloqueada |
| Regressão logística | Sementes 1–2 concluídas | Sementes 1–5 bloqueadas |
| CatBoost CPU | Sementes 1–2 concluídas | Sementes 1–5 bloqueadas |
| Relatório e figura | Produzidos e verificados | Bloqueados |
| Exportação protegida | Testada em dados fabricados | Requer autorização do artefato e do destino |

## Evidência executada

- `uv sync --locked --group transport` e `uv lock --check` terminaram com código 0. Windows x64, Python 3.12.14 e CatBoost 1.2.10. O lock contém hashes de distribuição e as versões do ambiente efetivo constam do manifesto de execução.
- `python -m pytest --basetemp .pytest_cache/transport-focus-b tests/test_transport.py tests/test_transport_cohorts.py` terminou com 21 aprovações e código 0. As regressões cobrem CSV truncado, pareamento de imputação, isolamento por paciente, pesos do bootstrap, invariância dos ajustes, RPS, recusa segura, supressão complementar e timeout seguido de retomada.
- `python -m pytest --basetemp .pytest_cache/transport-full-4102bfb` terminou com **397 aprovações, 5 pulados e código 0**, em 112,73 segundos. O teste histórico `test_coherent_preview_restores_scoped_secondary_sections_and_independent_cost` emitiu um aviso de classe ausente no alvo fabricado.
- `python -m triagebench.transport run --mode synthetic --stage audit --out <run>`, `status --out <run>`, `run --mode synthetic --stage all --out <run>` e a mesma chamada de retomada terminaram com código 0. Após a auditoria isolada, as demais etapas constavam como pendentes. As sete etapas concluíram e a retomada reutilizou os sete recibos.
- A repetição a partir de outra pasta de execução completou as sete etapas com hashes idênticos para os artefatos de cada recibo, inclusive figura e relatório. `export --out <run> --destination <destino>` retornou 0. A verificação confirmou ausência de contagens numéricas positivas abaixo de 11. A figura PNG foi validada em 1050 × 600.
- Ruff nos módulos e testes da campanha, `git diff --check`, hook de governança e `scripts/check_gitignore.sh` passaram. As 17 iscas de dados foram ignoradas. A branch foi publicada incrementalmente e o SHA remoto de `main` permaneceu na base `82079eaef453714195fe22e3de420dbea04388f3`.

Os manifestos, pedidos, recibos e marcadores das duas rodadas estão sob `%LOCALAPPDATA%/mimic-ed-mc-med-campaign/` em `smoke-verified-4102bfb` e `smoke-repeat-4102bfb`. As duas rodadas registram sua própria matriz, configuração, sementes, comando, ambiente, horários, códigos de saída e hashes. Os relatórios e as figuras dessas pastas usam somente dados fabricados.

## Revisão independente

O revisor de desenho recomendou estimação com piso de 200 pacientes efetivos por célula e justificou esse piso em uma simulação independente. A revisão científica reproduziu a OR de referência, os limites do RPS e os resultados possíveis de um bootstrap com dois pacientes. Também verificou o isolamento dos conjuntos de Boston e o pareamento estocástico. Identificou três bloqueadores. A projeção agora rejeita registro CSV truncado, o pareamento entre coortes aguarda decisão de comparabilidade e o intervalo de uma coorte é preservado quando só a outra carece de suporte. As correções passaram nas regressões finais.

A revisão de integração identificou um desvio de caminhos em inventário sintético, possibilidade de reutilizar relatório após mudar o parecer, recibos pouco vinculados à execução e timeout exibido como pendência. O executor passou a gerar as entradas fabricadas no diretório de cada tentativa, prendeu o parecer aos recibos, validou o confinamento de caminhos e passou a exibir o timeout. O reteste independente aceitou o fluxo sintético e a retomada na revisão intermediária. O coordenador repetiu a matriz e os checks no SHA consolidado.

## Bloqueio e retomada empírica

A evidência de 08/11/2026, incluindo as alterações locais de governança da árvore original, documenta um escopo de auditoria anterior do COTB em Q-FLEX. Confirme nesta campanha a rota exata de executor, host, conta pessoal, finalidade, cobertura institucional e artefatos para MC-MED 1.0.1, MIMIC-IV-ED 2.2 e a projeção de idade MIMIC-IV Hosp 2.2. Os dois arquivos ED e a entrada Stanford constavam no inventário de caminhos do notebook. A projeção Hosp elegível não foi localizada na instalação registrada. Nenhum arquivo credenciado ou saída empírica foi aberto e nenhum job real foi lançado. O primeiro comando após a liberação é `run --mode empirical --stage audit` com a rota e as quatro projeções do [runbook](runbook.md).
