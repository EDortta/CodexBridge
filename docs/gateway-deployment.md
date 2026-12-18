# Implantação do Gateway no frida — comando canônico (#147)

**Única entrada operacional suportada:** `scripts/deploy_gateway.py`.
Não escolha scripts por número de PR. As rotinas de OAuth, staged-release
e PR145 são legadas e não devem ser utilizadas para novas implantações.

## Início

Em um worktree persistente do commit aprovado contendo o manifesto de release
(não usar o worktree da instalação ativa):

    cd /home/esteban/Sync/Projects/AI/CodexBridge-agent
    git fetch origin development
    git worktree add --detach /var/lib/codexbridge/gateway-release origin/development
    cd /var/lib/codexbridge/gateway-release
    git rev-parse HEAD                         # registre o SHA
    python3 scripts/codexbridge_deploy.py --target gateway --profile ref-code-only --check
    # somente após aprovação explícita:
    python3 scripts/codexbridge_deploy.py --target gateway --profile ref-code-only --apply

O comando imprime `DEPLOY_ID` **antes** de efetuar qualquer operação remota.
Copie esse ID ou leia o registro em `~/.local/state/codexbridge/gateway-deploy/jobs`.

Se o console fechar ou perder conexão, **não aplique novamente**:

    cd /var/lib/codexbridge/gateway-release
    python3 scripts/codexbridge_deploy.py --target gateway --resume gw-YYYYMMDDTHHMMSSZ-xxxxxxxx

Para ler apenas o histórico local:

    cd /var/lib/codexbridge/gateway-release
    python3 scripts/codexbridge_deploy.py --target gateway --status gw-YYYYMMDDTHHMMSSZ-xxxxxxxx

## Modelo de segurança

- `--check` é a operação padrão; `--apply` exige intenção explícita.
- Fonte: `deploy/gateway-release.json`, manifesto de hashes versionado.
- Perfil normal: `ref-code-only` (somente código, sem banco/migração). O perfil
  `schema-additive-0025` é a exceção única e já foi publicado; o baseline
  canônico reconhece seu receipt `success`/`published`. A versão instalada
  registrada para o Gateway é `fbc11b4940d6fc9b9bafb511040783a264a93aa7`;
  a próxima alteração de código inclui o bump de contrato 1.20.5 quando o
  operador aprovar o futuro deploy.
- Escopo: somente arquivos declarados em `gateway/`; baseline e destino
  devem corresponder exatamente ao manifesto. Misturas ou desvios bloqueiam.
- Execução do worker remoto em um serviço transitório `systemd-run`; ele não
  depende da sessão SSH/TTY ou do processo local para terminar.
- Sudo: tenta autorização já válida com `sudo -n`; caso necessário,
  solicita a senha no terminal local e a passa pelo stdin de SSH sem PTY,
  sem gravar ou passar por argv, logs ou variáveis de ambiente.
- O worker faz backup privado, substituição de arquivos por rename atômico,
  restart, polling de `/health` e rollback com novo health check.
- O recibo remoto é persistido em diretório de staging com permissão privada,
  enquanto os logs de diagnóstico permanecem exclusivamente no frida.
- Reexecução da entrada `--resume` apenas consulta o recibo já existente;
  nunca dispara outro deploy.
- O publicador existente `publisher.py` é usado para publicar um manifesto
  sanitizado em development-evidences. Falha de publicação permanece pendente
  para nova tentativa com `--resume`.
- O destino SSH canônico é `frida` na porta `2200`; quando o transporte GitHub
  SSH precisar atravessar filtragem, usar o endpoint SSH na porta `443`.
- Antes do apply, coletar o SHA do worktree, o check-only, hashes do manifesto,
  receipt e resultado de saúde; não repetir migração nem criar mecanismo
  paralelo de deploy.

## Limites explícitos

Esta primeira versão cobre deploy code-only e desconexão do console.
Não autoriza migrações de banco, não trata falha elétrica durante aplicação
e não garante rollback transacional de múltiplos arquivos se a máquina
perder energia entre renames. Esses casos exigem um perfil de release
separado com staging por diretório, controle de versão e rollback próprio.

Não usar `--apply` antes do CI e de uma revisão do mecanismo de segurança.
Depois do merge, executar a suíte de contrato (codemap e publicação imutável),
o workflow completo e registrar screenshots/medições locais quando houver
navegador disponível. Alterações futuras apenas de código devem usar
`--profile ref-code-only`; esse perfil não repete a migração 0025.
