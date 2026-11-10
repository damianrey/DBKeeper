# Envio online dos backups (SFTP) - plano, ainda não implementado

Status: **proposta para análise**. Nada deste documento existe no código.

## Decisões já tomadas

- Primeiro destino: **SFTP** (servidor/VPS Linux ou NAS com SSH). O módulo deve permitir outros destinos depois (S3 compatível, Google Drive).
- O envio acontece **depois de cada backup verificado**. Uma falha de envio não invalida o backup local, mas aparece no histórico e na notificação.
- Sem retenção remota na primeira versão.
- **Opcional e desligado por padrão**: `upload_enabled = False` em `[Upload]` no `settings.ini`. Sem a seção, o programa se comporta exatamente como hoje. Pela interface, o envio pode ser desativado a qualquer momento sem apagar as credenciais salvas.

## Dependência

- `paramiko>=3.4,<4` em `requirements.txt`.
- Em `requirements-win7.txt`, também `bcrypt<4.1` e `pynacl<1.6` (versões mais novas usam Rust/wheels sem suporte ao Windows 7).
- `DBKeeper.spec` não deve precisar de mudança (conferir no build que o `paramiko` entrou).

## Novo módulo `backup_app/upload.py`

```
class UploadError(Exception)
@dataclass UploadResult: database, local_path, remote_path, success, message, size
class Uploader (interface): test() -> str; upload(local, remote_name, progress) -> str; close()
class SftpUploader(Uploader)            # paramiko
def make_uploader(settings, creds)      # por settings.upload_provider ("sftp"); ponto de extensão
def upload_results(settings, creds, results, on_progress) -> List[UploadResult]
```

Regras do `SftpUploader`:

- Autenticação por senha **ou** chave privada (arquivo + senha da chave).
- Host key por confiança no primeiro uso: "Testar conexão" grava o fingerprint SHA-256 em `settings.ini`; os envios seguintes rejeitam se ele mudar. Sem fingerprint salvo, o envio recusa e pede o teste.
- Grava em `pasta_remota/<mysql|sql>/<nome>.part`, confere o tamanho remoto e renomeia para o nome final (mesmo padrão atômico do dump local).
- Tempo limite configurável (padrão 30 s), keepalive de 30 s, progresso por callback do `sftp.put`.
- Pula resultados sem `path` ou cujo arquivo não é legível desta máquina (`.bak` gravado em pasta de outro servidor SQL), com mensagem clara.

## Configurações (`settings.py`)

- `AppSettings`: `upload_enabled`, `upload_provider`, `sftp_host`, `sftp_port` (22), `sftp_remote_dir`, `sftp_host_key`, `sftp_timeout` (30). Seção `[Upload]` em `load_settings` e `save_settings`.
- Segredos em `dbcredentials.ini`, cifrados com a mesma chave Fernet/DPAPI: usuário, senha, caminho da chave privada e senha da chave, numa seção `[SFTP]` (`SftpCredentials` dentro de `DbCredentials`).

## Integração no backup (`backup.py`)

- `BackupResult`: `uploaded`, `remote_path`, `upload_message`.
- `BackupReport`: `upload_error`, propriedade `upload_failed` (não altera `success`) e uma linha no `summary()`.
- Em `run_backup`, depois dos backups e ainda dentro do lock: `if settings.upload_enabled:` chama `upload_results` num `try/except` próprio. O progresso mostra "Enviando: banco (n de m)".
- Rodar com o lock significa que um envio longo atrasa o próximo backup agendado; avaliar se isso é aceitável ou se o envio deve ter fila própria.

## Histórico (`history.py`)

- `DatabaseEntry`: `uploaded`, `remote`. O `_parse` já ignora campos desconhecidos.
- `evaluate`: backup ok com envio falho vira aviso "Backup feito, envio pendente".

## Interface (`ui.py`)

- Nova aba **Envio online**, no padrão da aba Conexões: interruptor para habilitar, host, porta, usuário, senha ou chave, pasta remota, tempo limite.
- Botões **Testar conexão** (grava e mostra o fingerprint) e **Enviar último backup agora**.
- Registrar a aba em `_sections()` e `_reload_saved()` para o aviso de alterações não salvas.
- Início: mostrar o resultado do envio por banco; bandeja: aviso "Backup concluído, mas o envio falhou".

## Verificação prevista

- Teste unitário com servidor SFTP local em thread (paramiko): upload com `.part` e renomeação, tamanho conferido, fingerprint errado rejeitado, falha de rede sem exceção.
- Teste de `run_backup` com bancos simulados: envio falho mantém `success` verdadeiro e preenche `upload_error`; envio desativado não chama o módulo.
- Teste manual contra um servidor SFTP real antes de liberar.

## Fora do escopo desta versão

Retenção remota, S3/Google Drive, criptografia do arquivo antes do envio (recomendada se o destino não for de confiança), limite de banda.
