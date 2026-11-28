# Execução e retomada

## Sintético em Windows

Execute a partir do worktree da campanha com Python 3.12. `uv.lock` fixa todas as dependências da campanha. O grupo `transport` instala CatBoost 1.2.10 da distribuição oficial, sob licença Apache-2.0. As tabelas do teste são fabricadas a partir de uma semente fixa. [CatBoost](https://github.com/catboost/catboost/blob/v1.2.10/LICENSE)

```powershell
uv sync --locked --group transport
$state = Join-Path $env:LOCALAPPDATA 'mimic-ed-mc-med-campaign'
$out = Join-Path $state 'smoke-from-clean-checkout'
$python = '.venv/Scripts/python.exe'
& $python -m triagebench.transport run --mode synthetic --stage audit --out $out
& $python -m triagebench.transport status --out $out
& $python -m triagebench.transport run --mode synthetic --stage all --out $out
& $python -m triagebench.transport run --mode synthetic --stage all --out $out
& $python -m triagebench.transport export --out $out --destination (Join-Path $state 'synthetic-protected.json')
& $python -m pytest --basetemp (Join-Path $state ('pytest-' + [guid]::NewGuid()))
```

No Linux, use `.venv/bin/python` e um diretório privado existente em sua conta. Prepare as dependências públicas com `uv sync --locked --group transport` antes de entrar na etapa reservada. Execute o Python do ambiente diretamente nessa etapa. O executor não depende de acesso à rede e o controller imprime somente estados de etapas, códigos fixos de recusa e tipos de falha. As mensagens completas dos parsers de dados não saem do worker. Status `0` indica execução concluída, `1` falha, `2` recusa de configuração ou escopo, `3` bloqueio pelo protocolo empírico e `130` interrupção.

## Etapa reservada com dados reais

Pendente no início da campanha. Os registros de novembro da árvore COTB descrevem uma etapa local específica na Q-FLEX e uma liberação específica de resultados agregados. A documentação pública estabelece uso pessoal e proteção de acesso dos dados. Exigir registro aplicável ao novo executor, ao host e à conta pessoal, à finalidade institucional e às classes de resultado do estudo. Verificar os acordos e a proteção dos arquivos para MC-MED 1.0.1, MIMIC-IV-ED 2.2 e MIMIC-IV Hosp 2.2. Se houver só autorização de auditoria, registrar apenas essa classe de artefato. Mantenha os CSVs imutáveis e os diretórios privados fora do Git, da ponte e de sincronizadores. Em Windows o operador verifica as ACLs efetivas do diretório de entrada e de saída sem ampliá-las. Em POSIX o executor exige diretório de saída e raiz privada com dono da conta corrente e acesso sem permissões de grupo ou outros. [Política do projeto](../data_governance.md) · [Elegibilidade](../data_service_eligibility.md) · [DUA MC-MED](https://physionet.org/content/mc-med/view-dua/1.0.1/) · [DUA MIMIC-IV-ED](https://physionet.org/content/mimic-iv-ed/view-dua/2.2/) · [DUA MIMIC-IV Hosp](https://physionet.org/content/mimiciv/view-dua/2.2/) · [PhysioNet](https://physionet.org/news/post/llm-responsible-use/)

O registro `route.local.json` fica na raiz privada e fora da pasta do run. Sua existência não constitui autorização. Preencha com referência a uma autorização aplicável obtida fora do programa e seus termos. A conta e o host devem coincidir com o retorno local de `getpass.getuser()` e `socket.gethostname()`. O exemplo contém campos ilustrativos. Ausência de arquivo, host/conta divergente, inputs divergentes ou classe de artefato ausente impedem a etapa.

```json
{
  "protocol": "mimic-iv-ed-2.2-to-mc-med-1.0.1-v1",
  "executor": "triagebench.transport",
  "authorization_reference": "<referência do registro institucional aplicável>",
  "purpose": "<finalidade coberta>",
  "institutional_scope": "<termos aplicáveis aos três componentes>",
  "datasets": {"boston_ed": "2.2", "boston_age": "MIMIC-IV 2.2", "stanford": "1.0.1"},
  "host": "<host aprovado>",
  "account": "<conta pessoal aprovada>",
  "verified_private_inputs_and_outputs": true,
  "external_telemetry_disabled": true,
  "private_root": "<diretório privado aprovado>",
  "input_paths": {
    "boston_triage": "<triage.csv.gz>",
    "boston_edstays": "<edstays.csv.gz>",
    "boston_patients": "<patients.csv.gz do Hosp 2.2>",
    "stanford_visits": "<visits.csv 1.0.1>"
  },
  "provisioned_input_sha256": {},
  "authorized_artifacts": ["local_audit"]
}
```

Se o provedor já verificou os hashes dos arquivos, registre-os por chave de entrada. O processo vincula os metadados de arquivo e verifica identidade ao redor de cada leitura projetada. O campo de hash guarda a atestação já disponível. No modo real o executor abre as colunas allowlisted e conserva as projeções e modelos ajustados em memória. O relatório completo e as tabelas e figuras reais ficam no diretório local aprovado. Confirme previamente a autorização de `local_audit`, `local_association`, `local_prediction` e `local_report` para uma execução completa. Alterações no escopo ou registro de rota produzem uma nova identidade de run. Se a aprovação inicial cobrir apenas a auditoria, use outro run ID na etapa ampliada e obtenha novo parecer vinculado ao respectivo recibo.

```powershell
$private = '<diretório privado aprovado>'
$run = Join-Path $private 'transport-empirical-v1'
$route = Join-Path $private 'route.local.json'
$ed = 'C:/datasets/mimic-iv-ed/extracted/mimic-iv-ed-2.2/ed'
$hospitalPatients = '<caminho autorizado MIMIC-IV Hosp v2.2/hosp/patients.csv.gz>'
$stanfordVisits = Join-Path $env:USERPROFILE 'Downloads/visits.csv'
$arguments = @('--mode','empirical','--out',$run,'--route',$route,
  '--boston-triage',(Join-Path $ed 'triage.csv.gz'),
  '--boston-edstays',(Join-Path $ed 'edstays.csv.gz'),
  '--boston-patients',$hospitalPatients,
  '--stanford-visits',$stanfordVisits)
& .venv/Scripts/python.exe -m triagebench.transport run @arguments --stage audit
```

Um operador elegível examina o resultado local de suporte e a documentação, registra a comparabilidade das seis definições e confirma o escopo observado. `comparability.local.json` fica na pasta do run. O hash liga o parecer à auditoria, não contém dado de paciente e pode ser obtido localmente. Se o parecer for negativo, use `false` com a justificativa. Um parecer de amostras observadas admite que a cobertura da reanimação em Stanford permaneça desconhecida. Se o parecer não existir e faltar suporte para a comparação, o processo pode gerar apenas o diagnóstico local.

```powershell
(Get-FileHash -Algorithm SHA256 (Join-Path $run 'stages/audit/receipt.json')).Hash.ToLowerInvariant()
```

```json
{
  "audit_receipt_sha256": "<hash do recibo da auditoria neste run>",
  "reviewer_reference": "<referência do operador habilitado>",
  "scope": "observed_cohorts",
  "comparable": true,
  "rationale": "<justificativa local apoiada na documentação e nas verificações>"
}
```

```powershell
& .venv/Scripts/python.exe -m triagebench.transport run @arguments --stage all --comparability (Join-Path $run 'comparability.local.json')
& .venv/Scripts/python.exe -m triagebench.transport status --out $run
```

A única exportação de resultados automatizada é `pattern_counts_v1`, uma tabela de contagens disjuntas por ESI e padrão. Requer cláusula `export` no registro com `artifact`, `authorization_reference` e `destination` exato. A linha inteira é suprimida quando alguma célula contém 1–10 visitas. A regra cobre a supressão primária e complementar e exclui totais e percentuais. Revise cruzamentos com quaisquer outras divulgações antes de autorizar a saída. Os outros artefatos reais permanecem locais. A saída protegida só é escrita em destino privado e explícito.

## Retomar ou acompanhar

`manifest.json` registra identidade do código, configuração, ambiente, entradas e matriz. Cada tentativa conserva `request.json` e `controller.json`, e as concluídas têm recibo com hashes. O diagnóstico seguro da falha fica no `failure.json` local. O status distingue execução ativa, interrupção, falha, orçamento de tentativas esgotado e gate encerrado. A CLI reutiliza automaticamente estágios com recibos válidos, confere o lock de processo e deixa as sementes independentes continuarem se uma semente falhar. Para refazer a etapa que falhou, repita o mesmo comando uma vez após diagnóstico. O orçamento de duas tentativas impede relançamento infinito. Mudança de código, dependências, configuração, rota ou dados requer novo run ID. O julgamento de comparabilidade também fica imutavelmente vinculado à associação, às sementes e ao relatório.

Para execução longa em Linux, depois da autorização e da checagem do host, aplique o perfil de `configs/profiles/x299.yaml` e os limites mais restritivos do [runbook do servidor](../runbook_server.md). Use o mesmo mecanismo documentado `nohup setsid` para destacar o processo, com PID e log privado de estados, um worker e duas threads. Confirme processo, PID, SHA, temperatura, RAM e disco antes de relançar. No x299 deixe livre a carga de mamografia e use o monitor térmico do host. Se o host não oferece o monitor ou estiver ocupado, a etapa permanece sem rota operacional. O piloto sintético local mede o custo do fluxo; ele não dimensiona um treino no dado real.

O checkpoint do coordenador, em `%LOCALAPPDATA%/mimic-ed-mc-med-campaign/checkpoint.md`, registra a sessão, a última cota confiável e o próximo comando. Abra o worktree e use `codex resume` com o ID registrado localmente.
