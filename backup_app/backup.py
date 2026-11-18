"""Execução dos backups.

Este módulo não usa Qt nem widgets: lê apenas os arquivos de configuração e a
chave. Por isso pode rodar com segurança em uma thread de segundo plano ou
direto pela linha de comando (DBKeeper.py --backup), por exemplo a
partir do Agendador de Tarefas do Windows.

Compatibilidade de versões:
* MySQL: 5.1 (majoritário) até 5.5, 5.6, 5.7 e 8.x
* SQL Server: 2008 / 2008 R2, 2012, 2014, 2016, 2017 e 2019
"""

import glob
import gzip
import os
import re
import shutil
import subprocess
import tempfile
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Callable, Dict, Iterator, List, Optional, Tuple

from .locks import InterProcessLock
from . import history
from .log_config import error_log, exception_log, main_log
from .paths import BACKUP_LOCK_FILE, CONTENT_DIR
from .security import SecretBox, load_key
from .settings import (
    AppSettings, MySQLCredentials, SQLServerCredentials, load_credentials, load_settings,
)

MYSQL_FOLDER = "mysql"
SQL_FOLDER = "sql"

# Bancos internos do MySQL que não devem ser copiados
MYSQL_EXCLUDED_DATABASES = {"information_schema", "performance_schema", "mysql", "sys", "test"}
SQLSERVER_SYSTEM_DATABASES = {"master", "model", "msdb", "tempdb"}

# Caminhos comuns do MySQL 5.1 (32 e 64 bits) têm prioridade por ser a versão majoritária
LEGACY_MYSQLDUMP_PATHS = (
    r"C:\Program Files (x86)\MySQL\MySQL Server 5.1\bin\mysqldump.exe",
    r"C:\Program Files\MySQL\MySQL Server 5.1\bin\mysqldump.exe",
)

CONNECT_TIMEOUT = 10                 # segundos para abrir conexão
MYSQLDUMP_TIMEOUT = 4 * 60 * 60      # 4h: um dump travado não pode bloquear os próximos backups
DUMP_END_MARKER = b"-- Dump completed"  # o mysqldump só escreve esta linha ao terminar

# Evita que uma janela de console pisque a cada mysqldump em um app sem console
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Progresso: (nome para exibir, bancos já concluídos, total de bancos, fração do banco atual).
# A fração vai de 0 a 1, ou é UNKNOWN quando não há como medir.
ProgressCallback = Callable[[str, int, int, float], None]
FractionCallback = Callable[[float], None]
UNKNOWN = -1.0
_POLL_SECONDS = 0.5
_PERCENT_PATTERN = re.compile(r"(\d+)\s+percent processed", re.IGNORECASE)


def throttled(callback: Optional[FractionCallback]) -> Optional[FractionCallback]:
    """Repassa a fração só quando o percentual inteiro muda (evita milhares de sinais para a interface)."""
    if callback is None:
        return None
    last = [-1]

    def report(fraction: float) -> None:
        fraction = min(max(fraction, 0.0), 1.0)
        percent = int(fraction * 100)
        if percent != last[0]:
            last[0] = percent
            callback(fraction)

    return report


def sub_range(callback: Optional[FractionCallback], start: float, span: float) -> Optional[FractionCallback]:
    """Converte a fração de uma etapa (0 a 1) para o trecho [start, start + span] da operação inteira."""
    if callback is None:
        return None
    return lambda fraction: callback(start + span * min(max(fraction, 0.0), 1.0))


class BackupAlreadyRunning(RuntimeError):
    pass


@dataclass
class BackupResult:
    engine: str
    database: str
    success: bool
    message: str
    path: Optional[str] = None
    verified: bool = False


@dataclass
class BackupReport:
    origin: str = ""
    started: datetime = field(default_factory=datetime.now)
    finished: Optional[datetime] = None
    results: List[BackupResult] = field(default_factory=list)
    error: Optional[str] = None  # erro geral (antes de chegar aos bancos)

    @property
    def success(self) -> bool:
        return self.error is None and bool(self.results) and all(r.success for r in self.results)

    @property
    def failures(self) -> List[BackupResult]:
        return [r for r in self.results if not r.success]

    def summary(self) -> str:
        if self.error:
            return self.error
        if not self.results:
            return "Nenhum banco de dados foi copiado."
        ok = len(self.results) - len(self.failures)
        text = f"{ok} de {len(self.results)} backup(s) concluído(s)."
        if self.failures:
            text += " Falhas: " + ", ".join(f"{r.engine}/{r.database}" for r in self.failures)
        return text


# ---------------------------------------------------------------------------
# MySQL (5.1 até 8.x)
# ---------------------------------------------------------------------------
def connect_mysql(creds: MySQLCredentials):
    """Conecta ao MySQL (5.1 a 8.x). Usada tanto no teste quanto no backup.

    Importante para o MySQL 5.1:
    * O MySQL 5.1 NÃO possui o charset 'utf8mb4' (introduzido no 5.5.3).
      Drivers modernos (PyMySQL >= 1.0 e mysql-connector >= 8.0) enviam
      'utf8mb4' por padrão, causando erro 1115 ("Unknown character set: 'utf8mb4'").
      Por isso usamos 'utf8' (aceito tanto no 5.1 quanto no 5.5/5.7/8.x).
    * No mysql-connector-python usamos use_pure=True para manter compatibilidade
      com o protocolo/handshake de servidores 5.1.
    """
    errors = []

    try:
        import pymysql
        for charset in ("utf8", None):
            try:
                kwargs = dict(
                    host=creds.host,
                    user=creds.user,
                    password=creds.password,
                    port=int(creds.port),
                    connect_timeout=CONNECT_TIMEOUT,
                )
                if charset:
                    kwargs["charset"] = charset
                return pymysql.connect(**kwargs)
            except Exception as exc:
                errors.append(f"PyMySQL({charset or 'default'}): {exc}")
                # Se for erro de usuário/senha ou conexão recusada, não precisa repetir com outro charset
                if "1115" not in str(exc) and "character set" not in str(exc).lower():
                    break
    except ImportError:
        errors.append("PyMySQL não instalado")

    try:
        import mysql.connector
        for extra in ({"charset": "utf8", "use_pure": True}, {"charset": "utf8"}):
            try:
                return mysql.connector.connect(
                    host=creds.host,
                    user=creds.user,
                    password=creds.password,
                    port=int(creds.port),
                    connection_timeout=CONNECT_TIMEOUT,
                    **extra,
                )
            except Exception as exc:
                errors.append(f"mysql-connector: {exc}")
                if "1115" not in str(exc) and "character set" not in str(exc).lower():
                    break
    except ImportError:
        errors.append("mysql-connector-python não instalado")

    raise ConnectionError(" | ".join(errors))


def get_mysql_databases_and_version(creds: MySQLCredentials) -> Tuple[List[str], str]:
    """Retorna (lista_de_bancos, versao_do_servidor)."""
    connection = connect_mysql(creds)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT VERSION()")
            version_row = cursor.fetchone()
            server_version = str(version_row[0]) if version_row else ""

            cursor.execute("SHOW DATABASES")
            databases = [row[0] for row in cursor.fetchall()]
            return databases, server_version
        finally:
            cursor.close()
    finally:
        connection.close()


def mysql_database_sizes(creds: MySQLCredentials) -> Dict[str, int]:
    """Tamanho aproximado (dados + índices) de cada banco; vazio se o servidor não informar."""
    try:
        connection = connect_mysql(creds)
    except Exception:
        return {}
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT table_schema, SUM(data_length + index_length) "
                           "FROM information_schema.tables GROUP BY table_schema")
            return {str(name): int(size or 0) for name, size in cursor.fetchall()}
        finally:
            cursor.close()
    except Exception as exc:
        main_log.info(f"MySQL: tamanho dos bancos indisponível, progresso sem estimativa ({exc}).")
        return {}
    finally:
        connection.close()


def list_mysql_databases(creds: MySQLCredentials) -> List[str]:
    databases, _version = get_mysql_databases_and_version(creds)
    return databases


def find_mysqldump(configured: str = "") -> Optional[str]:
    """Localiza o mysqldump: caminho configurado > MySQL 5.1 > PATH > demais versões instaladas."""
    if configured:
        return configured if Path(configured).is_file() else None
    for legacy in LEGACY_MYSQLDUMP_PATHS:
        if Path(legacy).is_file():
            return legacy
    found = shutil.which("mysqldump")
    if found:
        return found
    candidates = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "ProgramW6432"):
        base = os.environ.get(env)
        if base:
            candidates += glob.glob(os.path.join(base, "MySQL", "MySQL Server *", "bin", "mysqldump.exe"))
            candidates += glob.glob(os.path.join(base, "MariaDB*", "bin", "mysqldump.exe"))
    return candidates[0] if candidates else None


def _write_mysql_defaults_file(creds: MySQLCredentials) -> Path:
    """Cria um arquivo temporário --defaults-extra-file compatível com MySQL 5.1 a 8.x.

    Vantagens sobre passar -p na linha de comando ou depender apenas de MYSQL_PWD:
    * Funciona em todas as versões do mysqldump (5.1, 5.5, 5.6, 5.7, 8.x);
    * Não expõe a senha na lista de processos do Windows;
    * Trata corretamente caracteres especiais (#, ;, ", ', espaços) na senha.
    """
    def escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    content = (
        "[client]\n"
        f'host="{escape(creds.host)}"\n'
        f"port={int(creds.port)}\n"
        f'user="{escape(creds.user)}"\n'
        f'password="{escape(creds.password)}"\n'
    )
    # Pasta do próprio programa (não o %TEMP% compartilhado) para o arquivo com a senha
    secret_dir = CONTENT_DIR / "tmp"
    secret_dir.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix="bp_mysql_", suffix=".cnf", text=True, dir=str(secret_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return Path(temp_path)


def mysql_charset(server_version: str) -> str:
    """utf8mb4 a partir do MySQL 5.5.3 (utf8 corta caracteres de 4 bytes, como emojis); utf8 antes disso."""
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", server_version or "")
    if match and tuple(int(part) for part in match.groups()) >= (5, 5, 3):
        return "utf8mb4"
    return "utf8"


def _run_mysqldump_cmd(
    mysqldump: str,
    defaults_file: Path,
    creds: MySQLCredentials,
    database: str,
    partial: Path,
    extra_flags: List[str],
    charset: str = "utf8",
    on_size: Optional[Callable[[int], None]] = None,
) -> subprocess.CompletedProcess:
    # IMPORTANTE: --defaults-extra-file DEVE ser o primeiro argumento do mysqldump
    command = [
        mysqldump,
        f"--defaults-extra-file={defaults_file}",
        f"--host={creds.host}",
        f"--port={creds.port}",
        f"--user={creds.user}",
        f"--default-character-set={charset}",
        *extra_flags,
        f"--result-file={partial}",
        database,
    ]
    env = os.environ.copy()
    env.pop("MYSQL_PWD", None)  # a senha vai só pelo --defaults-extra-file
    # Popen em vez de run: enquanto o mysqldump roda, o tamanho do arquivo mostra o andamento.
    # O stderr vai para um arquivo temporário para o pipe nunca encher e travar o processo.
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=errors,
                                   creationflags=_NO_WINDOW)
        deadline = time.monotonic() + MYSQLDUMP_TIMEOUT
        try:
            while True:
                try:
                    returncode = process.wait(timeout=_POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() > deadline:
                        raise subprocess.TimeoutExpired(command, MYSQLDUMP_TIMEOUT)
                if on_size is not None:
                    try:
                        on_size(partial.stat().st_size)
                    except OSError:
                        pass
        except BaseException:
            process.kill()
            process.wait()
            raise
        errors.seek(0)
        stderr = errors.read().decode("utf-8", errors="replace")
    return subprocess.CompletedProcess(command, returncode, "", stderr)


def is_gzip(path) -> bool:
    return Path(path).name.lower().endswith(".gz")


@contextmanager
def dump_reader(path) -> Iterator[Tuple[BinaryIO, Callable[[], int]]]:
    """Abre um dump (.sql ou .sql.gz) para leitura.

    Devolve (leitor, posição): a posição é sempre a do arquivo em disco, então serve
    para medir o progresso comparando com o tamanho do arquivo, comprimido ou não.
    """
    with open(path, "rb") as raw:
        if is_gzip(path):
            with gzip.GzipFile(fileobj=raw, mode="rb") as reader:
                yield reader, raw.tell
        else:
            yield raw, raw.tell


def gzip_dump_is_complete(path: Path) -> bool:
    """Descomprime o arquivo inteiro (confere o CRC) e procura o marcador final do mysqldump.

    Não depende do nome: serve também para nome.sql.gz.part, que ainda não termina em .gz.
    """
    tail = b""
    try:
        with gzip.open(path, "rb") as file:
            for chunk in iter(lambda: file.read(1 << 20), b""):
                tail = (tail + chunk)[-1024:]
    except (OSError, EOFError, zlib.error):
        return False
    return DUMP_END_MARKER in tail


def dump_is_complete(path: Path) -> bool:
    """Um dump interrompido não tem a linha final, mesmo que o mysqldump não acuse erro.

    Num .gz a descompressão inteira também confere o CRC: um arquivo truncado ou corrompido
    é recusado.
    """
    if is_gzip(path):
        return gzip_dump_is_complete(path)
    with open(path, "rb") as file:
        file.seek(0, os.SEEK_END)
        file.seek(max(0, file.tell() - 1024))
        return DUMP_END_MARKER in file.read()


def _compress_file(source: Path, destination: Path, on_fraction: Optional[FractionCallback] = None) -> None:
    """Comprime `source` em gzip (nível 6) em blocos, sem carregar o dump na memória."""
    total = max(source.stat().st_size, 1)
    done = 0
    with open(source, "rb") as reader, open(destination, "wb") as raw:
        # filename="" e mtime=0: o cabeçalho não leva o caminho do .part nem a hora
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6, mtime=0) as writer:
            for chunk in iter(lambda: reader.read(1 << 20), b""):
                writer.write(chunk)
                done += len(chunk)
                if on_fraction is not None:
                    on_fraction(min(1.0, done / total))
        raw.flush()
        os.fsync(raw.fileno())


def _dump_mysql(
    mysqldump: str,
    creds: MySQLCredentials,
    database: str,
    destination: Path,
    server_version: str = "",
    estimate: Optional[int] = None,
    on_fraction: Optional[FractionCallback] = None,
) -> BackupResult:
    # Destino .sql.gz: o mysqldump grava nome.sql.part, que depois vira nome.sql.gz.part e,
    # verificado, nome.sql.gz. Destino .sql: grava nome.sql.part e renomeia, como sempre.
    compressed = is_gzip(destination)
    partial = destination.with_name((destination.name[:-3] if compressed else destination.name) + ".part")
    partial_gz = destination.with_name(destination.name + ".part") if compressed else None
    # Com compressão, o dump ocupa 0 a 80% da barra, a compressão até 95% e a verificação o resto
    dump_fraction = sub_range(on_fraction, 0.0, 0.8) if compressed else on_fraction
    defaults_file: Optional[Path] = None
    on_size = None
    if estimate and dump_fraction is not None:
        # O .sql não tem o mesmo tamanho do banco: é uma estimativa, e só chega a 100% ao terminar
        def on_size(size: int) -> None:
            dump_fraction(min(0.99, size / estimate))

    try:
        defaults_file = _write_mysql_defaults_file(creds)

        # Flags compatíveis do MySQL 5.1 ao 8.x:
        # --routines: inclui procedures e functions (disponível desde o MySQL 5.1.2)
        # --triggers: ativo por padrão, mas explícito para consistência
        # --single-transaction: cópia consistente de tabelas InnoDB sem travar o banco
        flags = ["--routines", "--triggers", "--single-transaction"]
        charset = mysql_charset(server_version)
        without_routines = False

        process = _run_mysqldump_cmd(mysqldump, defaults_file, creds, database, partial, flags, charset, on_size)
        stderr = (process.stderr or "").strip()

        # Um mysqldump antigo (ex.: 5.1) não conhece utf8mb4: repete com utf8.
        if process.returncode != 0 and charset != "utf8" and "character set" in stderr.lower():
            main_log.info(f"MySQL: repetindo backup de '{database}' com charset utf8 (o mysqldump não aceita {charset}).")
            charset = "utf8"
            process = _run_mysqldump_cmd(mysqldump, defaults_file, creds, database, partial, flags, charset, on_size)
            stderr = (process.stderr or "").strip()

        # Caso um mysqldump 8.0+ esteja sendo usado contra um servidor MySQL 5.1/5.5/5.7,
        # ele pode falhar reclamando de COLUMN_STATISTICS (1109). Reexecuta desativando a flag.
        if process.returncode != 0 and "column_statistics" in stderr.lower():
            flags.append("--column-statistics=0")
            process = _run_mysqldump_cmd(mysqldump, defaults_file, creds, database, partial, flags, charset, on_size)
            stderr = (process.stderr or "").strip()

        # Caso o usuário não tenha permissão de leitura em mysql.proc no MySQL 5.1 para --routines,
        # faz fallback sem --routines para não perder o backup das tabelas.
        if process.returncode != 0 and "mysql.proc" in stderr.lower():
            main_log.info(
                f"MySQL: repetindo backup de '{database}' sem '--routines' (permissão/compatibilidade)."
            )
            flags.remove("--routines")
            without_routines = True
            process = _run_mysqldump_cmd(mysqldump, defaults_file, creds, database, partial, flags, charset, on_size)
            stderr = (process.stderr or "").strip()

        if process.returncode != 0:
            raise RuntimeError(stderr or f"mysqldump retornou o código {process.returncode}")
        if not partial.is_file() or partial.stat().st_size == 0:
            raise RuntimeError("o arquivo gerado está vazio")
        if not dump_is_complete(partial):
            raise RuntimeError("o arquivo gerado está incompleto")

        # Só substitui o backup anterior quando o novo foi gerado com sucesso
        if compressed:
            _compress_file(partial, partial_gz, sub_range(on_fraction, 0.8, 0.15))
            if not gzip_dump_is_complete(partial_gz):  # descomprime tudo: confere o CRC e o marcador final
                raise RuntimeError("o arquivo comprimido está incompleto")
            os.replace(partial_gz, destination)
            try:
                partial.unlink()
            except OSError as unlink_error:
                error_log.error(f"Não foi possível apagar o dump temporário '{partial}': {unlink_error}")
        else:
            os.replace(partial, destination)
        if on_fraction is not None:
            on_fraction(1.0)
        if stderr:
            main_log.info(f"MySQL: avisos do mysqldump para '{database}': {stderr}")
        ver_info = f" (servidor {server_version})" if server_version else ""
        note = " ATENÇÃO: sem procedures e functions (o usuário não tem acesso a elas)." if without_routines else ""
        return BackupResult(
            "MySQL",
            database,
            True,
            f"MySQL{ver_info}: backup de {database} realizado e verificado em '{destination}'!{note}",
            str(destination),
            verified=True,
        )
    except subprocess.TimeoutExpired:
        message = f"Falha no backup da base de dados '{database}' do MySQL: tempo limite excedido."
    except Exception as exc:
        message = f"Falha no backup da base de dados '{database}' do MySQL. Erro: {exc}"
    finally:
        if defaults_file is not None:
            try:
                defaults_file.unlink()
            except OSError:
                pass

    for leftover in (partial, partial_gz):
        if leftover is None:
            continue
        try:
            leftover.unlink()
        except OSError:
            pass
    return BackupResult("MySQL", database, False, message)


# ---------------------------------------------------------------------------
# Nomes dos arquivos e retenção
# ---------------------------------------------------------------------------
# Os arquivos levam data e hora no nome (banco_2026-10-29_1200.sql), o que permite
# vários backups por dia. Os antigos são apagados pela retenção, não sobrescritos.
STAMP_FORMAT = "%Y-%m-%d_%H%M"
SAFETY_SUFFIX = "_antes_da_restauracao"  # cópia feita antes de substituir um banco
STAMP_FORMAT_SECONDS = "%Y-%m-%d_%H%M%S"  # cópias de segurança: dois "substituir" no mesmo minuto
_STAMP_PATTERN = r"(\d{4}-\d{2}-\d{2}_\d{4}(?:\d{2})?)"


_INVALID_FILE_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_file_part(database: str) -> str:
    """Nome do banco como pode aparecer num arquivo (o SQL Server aceita barras e dois-pontos nos nomes)."""
    return _INVALID_FILE_CHARS.sub("_", database)


def backup_file_name(database: str, stamp: str, extension: str) -> str:
    return f"{safe_file_part(database)}_{stamp}{extension}"


def list_backups(folder: Path, extension: str) -> Dict[str, List[Tuple[datetime, Path]]]:
    """Backups no padrão do programa, por banco, do mais antigo ao mais recente."""
    # Só os dumps do MySQL podem vir comprimidos (.sql.gz); .sql.part e .bak.part nunca entram
    gz = r"(?:\.gz)?" if extension == ".sql" else ""
    pattern = re.compile("(.+)_" + _STAMP_PATTERN + re.escape(extension) + gz + "$", re.IGNORECASE)
    backups: Dict[str, List[Tuple[datetime, Path]]] = {}
    globs = [f"*{extension}"] + ([f"*{extension}.gz"] if extension == ".sql" else [])
    for path in (found for glob_pattern in globs for found in folder.glob(glob_pattern)):
        match = pattern.match(path.name)
        if not match:
            continue
        try:
            text = match.group(2)
            moment = datetime.strptime(text, STAMP_FORMAT_SECONDS if len(text) > 15 else STAMP_FORMAT)
        except ValueError:
            continue
        backups.setdefault(match.group(1), []).append((moment, path))
    for items in backups.values():
        items.sort()
    return backups


def expired_backups(backups: List[Tuple[datetime, Path]], keep_days: int,
                    now: Optional[datetime] = None) -> List[Path]:
    """Arquivos fora do prazo de `keep_days` dias; o mais recente nunca entra na lista."""
    if keep_days <= 0:
        return []
    limit = (now or datetime.now()) - timedelta(days=keep_days)
    return [path for moment, path in backups[:-1] if moment < limit]


def backup_locations(settings: AppSettings) -> List[Tuple[str, Path, str]]:
    """Onde ficam os backups: (nome do banco de dados, pasta, extensão)."""
    custom = settings.sqlserver_backup_dir.strip()
    return [
        ("MySQL", settings.backup_root / MYSQL_FOLDER, ".sql"),
        ("SQL Server", Path(custom) if custom else settings.backup_root / SQL_FOLDER, ".bak"),
    ]


def retention_preview(settings: AppSettings, keep_days: int) -> List[Path]:
    """Backups que seriam apagados com o prazo de `keep_days` dias."""
    paths: List[Path] = []
    for _engine, folder, extension in backup_locations(settings):
        for database, backups in list_backups(folder, extension).items():
            if not database.endswith(SAFETY_SUFFIX):  # cópias de segurança não passam pela retenção
                paths += expired_backups(backups, keep_days)
    return paths


def apply_retention(folder: Path, database: str, extension: str, keep_days: int,
                    now: Optional[datetime] = None) -> int:
    """Apaga os backups de `database` mais antigos que `keep_days` dias.

    Só considera arquivos no padrão gerado pelo programa e nunca apaga o backup
    mais recente do banco (mesmo que seja antigo). Retorna quantos foram apagados.
    """
    backups = sorted(item for name, items in list_backups(folder, extension).items()
                     if name.lower() == safe_file_part(database).lower() for item in items)
    removed = 0
    for path in expired_backups(backups, keep_days, now):
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            error_log.error(f"Não foi possível apagar o backup antigo '{path}': {exc}")
    if removed:
        main_log.info(f"Retenção: {removed} backup(s) antigo(s) de {database} apagado(s) em '{folder}'.")
    return removed

_PART_SUFFIXES = (".sql.part", ".sql.gz.part", ".bak.part")


def cleanup_stale_parts(folder: Path, max_age_seconds: float = 3600) -> int:
    """Apaga temporários (.sql.part, .sql.gz.part, .bak.part) abandonados há mais de `max_age_seconds`.

    Arquivos recentes ficam: podem ser de um backup em andamento. Retorna quantos foram apagados.
    """
    removed = 0
    try:
        entries = list(Path(folder).iterdir())
    except OSError:
        return 0
    limit = time.time() - max_age_seconds
    for path in entries:
        if not path.name.lower().endswith(_PART_SUFFIXES):
            continue
        try:
            if path.is_file() and path.stat().st_mtime < limit:
                path.unlink()
                removed += 1
        except OSError as exc:
            error_log.error(f"Não foi possível apagar o temporário antigo '{path}': {exc}")
    if removed:
        main_log.info(f"{removed} arquivo(s) temporário(s) antigo(s) apagado(s) em '{folder}'.")
    return removed


def backup_mysql(settings: AppSettings, creds: MySQLCredentials, stamp: str,
                 on_progress: Optional[ProgressCallback] = None) -> List[BackupResult]:
    if not creds.configured:
        return [BackupResult("MySQL", "-", False, "MySQL: credenciais não configuradas.")]

    mysqldump = find_mysqldump(settings.mysqldump_path.strip())
    if not mysqldump:
        return [
            BackupResult(
                "MySQL",
                "-",
                False,
                "MySQL: mysqldump.exe não encontrado. Informe o caminho na aba Conexões.",
            )
        ]

    try:
        databases, server_version = get_mysql_databases_and_version(creds)
        main_log.info(f"Conexão com MySQL bem sucedida! Versão do servidor: {server_version or 'desconhecida'}")
    except Exception as exc:
        return [BackupResult("MySQL", "-", False, f"Erro ao conectar ao MySQL: {exc}")]

    folder = settings.backup_root / MYSQL_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    cleanup_stale_parts(folder)

    results = []
    targets = [database for database in databases if database.lower() not in MYSQL_EXCLUDED_DATABASES]
    sizes = mysql_database_sizes(creds) if on_progress is not None else {}
    for index, database in enumerate(targets):
        label = f"MySQL: {database}"
        on_fraction = None
        if on_progress is not None:
            on_progress(label, index, len(targets), 0.0 if sizes.get(database) else UNKNOWN)
            on_fraction = throttled(lambda fraction, label=label, index=index:
                                    on_progress(label, index, len(targets), fraction))
        extension = ".sql.gz" if settings.compress_backups else ".sql"
        destination = folder / backup_file_name(database, stamp, extension)
        result = _dump_mysql(mysqldump, creds, database, destination, server_version,
                             sizes.get(database), on_fraction)
        results.append(result)
        if result.success:  # uma falha nunca apaga os backups anteriores
            apply_retention(folder, database, ".sql", settings.retention_days)
    if not results:
        results.append(BackupResult("MySQL", "-", False, "MySQL: nenhum banco de dados de usuário encontrado."))
    return results


# ---------------------------------------------------------------------------
# SQL Server (2008, 2008 R2, 2012, 2014, 2016, 2017 e 2019 via pyodbc)
# ---------------------------------------------------------------------------
# Ordem de preferência de drivers ODBC:
# * ODBC Driver 17 / 13 / 11 e Native Client 10.0 / 11.0 funcionam muito bem
#   tanto com SQL Server 2008/2008 R2 quanto com 2012-2019.
# * ODBC Driver 18 exige TLS 1.2 e Encrypt=yes por padrão, o que pode falhar
#   contra um SQL Server 2008 sem patch TLS 1.2 se não passarmos Encrypt=no.
# * "SQL Server" (SQLSRV32.DLL) vem nativamente em todo Windows e serve como
#   fallback universal para SQL Server 2008+.
_PREFERRED_ODBC_DRIVERS = (
    "ODBC Driver 17 for SQL Server",
    "ODBC Driver 18 for SQL Server",
    "ODBC Driver 13.1 for SQL Server",
    "ODBC Driver 13 for SQL Server",
    "ODBC Driver 11 for SQL Server",
    "SQL Server Native Client 11.0",
    "SQL Server Native Client 10.0",
    "SQL Server",
)


def installed_odbc_drivers() -> List[str]:
    """Lista todos os drivers ODBC de SQL Server instalados na máquina, em ordem de preferência."""
    import pyodbc

    available = list(pyodbc.drivers())
    ordered = [d for d in _PREFERRED_ODBC_DRIVERS if d in available]
    for drv in available:
        if "sql server" in drv.lower() and drv not in ordered:
            ordered.append(drv)
    if not ordered:
        raise RuntimeError(
            "Nenhum driver ODBC do SQL Server está instalado. "
            "Instale o Microsoft ODBC Driver 17 for SQL Server."
        )
    return ordered


def pick_odbc_driver() -> str:
    return installed_odbc_drivers()[0]


def _odbc_value(value: str) -> str:
    """Escapa um valor da connection string ODBC."""
    if any(ch in value for ch in ";{}=") or value != value.strip():
        return "{" + value.replace("}", "}}") + "}"
    return value


def _server_candidates(creds: SQLServerCredentials) -> List[str]:
    """Gera variações de SERVER para lidar com instâncias nomeadas (2008-2019).

    Exemplo: se o usuário informou 'SERVIDOR\\SQLEXPRESS' e também preencheu a
    porta, tentamos primeiro com a porta e, se falhar (comum em drivers legados
    com instância nomeada), tentamos apenas 'SERVIDOR\\SQLEXPRESS'.
    """
    base = creds.server.strip()
    if not creds.port:
        return [base]
    with_port = f"{base},{creds.port}"
    if "\\" in base:
        return [with_port, base]
    return [with_port]


def _build_conn_str(
    driver: str,
    server: str,
    database: str,
    creds: SQLServerCredentials,
    encrypt_mode: Optional[str] = None,
) -> str:
    parts = [
        f"DRIVER={{{driver}}}",
        f"SERVER={_odbc_value(server)}",
        f"DATABASE={_odbc_value(database)}",
    ]
    if creds.user:
        parts += [f"UID={_odbc_value(creds.user)}", f"PWD={_odbc_value(creds.password)}"]
    else:
        parts.append("Trusted_Connection=yes")

    if encrypt_mode == "no":
        parts.append("Encrypt=no")
    elif encrypt_mode == "trust":
        parts.append("Encrypt=yes")
        parts.append("TrustServerCertificate=yes")
    return ";".join(parts) + ";"


def connect_sqlserver(
    creds: SQLServerCredentials,
    database: Optional[str] = None,
    autocommit: bool = False,
):
    """Conecta ao SQL Server (2008 a 2019) testando automaticamente os drivers e
    modos de criptografia instalados caso o primeiro driver falhe por versão/TLS."""
    import pyodbc

    drivers = installed_odbc_drivers()
    servers = _server_candidates(creds)

    # Lista de bancos para tentar abrir a sessão inicial:
    # se 'database' foi pedido explicitamente (ex.: 'master'), tenta 'master' e
    # depois o banco configurado (útil quando o login não tem permissão em master).
    db_candidates: List[str] = []
    for candidate in (database, creds.database, "master"):
        if candidate and candidate not in db_candidates:
            db_candidates.append(candidate)

    errors: List[str] = []
    for driver in drivers:
        # No ODBC Driver 18, testamos primeiro Encrypt=no (compatível com SQL 2008
        # sem TLS 1.2) e depois TrustServerCertificate=yes.
        if driver.startswith("ODBC Driver 18"):
            encrypt_modes: Tuple[Optional[str], ...] = ("no", "trust")
        elif driver.startswith("ODBC Driver 17"):
            encrypt_modes = (None, "no", "trust")
        else:
            encrypt_modes = (None,)

        for server in servers:
            for db_name in db_candidates:
                for enc in encrypt_modes:
                    conn_str = _build_conn_str(driver, server, db_name, creds, enc)
                    try:
                        conn = pyodbc.connect(
                            conn_str,
                            timeout=CONNECT_TIMEOUT,
                            autocommit=autocommit,
                        )
                        # Timeout de execução de comandos = 0 (sem limite), para
                        # que backups grandes em SQL 2008-2019 não expirem em 30s.
                        conn.timeout = 0
                        return conn
                    except Exception as exc:
                        msg = str(exc)
                        errors.append(f"[{driver}] {msg}")
                        # Se a falha foi de login/senha inválida (18456), não adianta
                        # tentar outros drivers com a mesma senha incorreta.
                        if "18456" in msg:
                            raise

    raise ConnectionError(errors[0] if errors else "Não foi possível conectar ao SQL Server.")


def quote_identifier(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def quote_literal(text: str) -> str:
    return "N'" + text.replace("'", "''") + "'"


def _report_percent(cursor, on_percent: Optional[FractionCallback]) -> None:
    """Lê as mensagens "N percent processed" que o SQL Server envia com WITH STATS."""
    if on_percent is None:
        return
    for message in getattr(cursor, "messages", None) or []:  # pyodbc 4.0.31+
        text = message[1] if isinstance(message, (tuple, list)) and len(message) > 1 else str(message)
        for match in _PERCENT_PATTERN.finditer(str(text)):
            on_percent(min(int(match.group(1)), 100) / 100)


def execute_all(cursor, statement: str, on_percent: Optional[FractionCallback] = None) -> None:
    cursor.execute(statement)
    _report_percent(cursor, on_percent)
    # É obrigatório consumir todas as mensagens de progresso do BACKUP e do RESTORE
    # em SQL Server 2008–2019; caso contrário o comando é abortado ao fechar a conexão.
    while cursor.nextset():
        _report_percent(cursor, on_percent)


def sqlserver_backup_path(settings: AppSettings, file_name: str) -> str:
    if settings.sqlserver_backup_dir.strip():
        # Pasta informada como o SQL Server a enxerga (pode ser em outra máquina)
        return str(PureWindowsPath(settings.sqlserver_backup_dir.strip()) / file_name)
    folder = settings.backup_root / SQL_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder / file_name)


_compression_fallback_logged = False


def _compression_unsupported(exc: Exception) -> bool:
    """Erro 1844: a edição (Express, 2008 não Enterprise...) não aceita BACKUP ... WITH COMPRESSION."""
    text = str(exc)
    lower = text.lower()
    if "compress" in lower and re.search(r"\(1844\)", text):
        return True
    return "compression" in lower and "not supported" in lower


def backup_and_verify(cursor, database: str, destination: str,
                      on_fraction: Optional[FractionCallback] = None, compress: bool = False) -> None:
    # Sintaxe T-SQL compatível de SQL Server 2008 até 2019+:
    # WITH INIT, FORMAT sobrescreve o arquivo (caso dois backups caiam no mesmo
    # minuto) em vez de acrescentar um novo backup ao mesmo .bak.
    # Pasta visível desta máquina: grava em nome.bak.part (que a lista de restauração e a
    # retenção ignoram), verifica e só então renomeia. Assim uma queda no meio não deixa um
    # .bak de aparência válida, nem um backup do mesmo minuto é sobrescrito antes da hora.
    # Pasta remota/inacessível: o SQL Server grava direto no nome final, como antes.
    final = Path(destination)
    use_part = final.parent.is_dir()
    written = destination + ".part" if use_part else destination
    if not use_part:
        main_log.info(f"Backup do SQL Server gravado direto em '{destination}' "
                      "(pasta não acessível desta máquina; sem arquivo temporário).")
    disk = quote_literal(written)
    try:
        # WITH CHECKSUM (SQL Server 2005+) detecta páginas corrompidas já na hora do backup
        # STATS = 5: o servidor avisa a cada 5%; a gravação conta 90% e a verificação os 10% restantes
        def run_backup(with_compression: bool) -> None:
            options = "INIT, FORMAT, CHECKSUM" + (", COMPRESSION" if with_compression else "") + ", STATS = 5"
            execute_all(cursor, f"BACKUP DATABASE {quote_identifier(database)} TO DISK = {disk} WITH {options}",
                        sub_range(on_fraction, 0.0, 0.9))

        if compress:
            try:
                run_backup(True)
            except Exception as exc:
                if not _compression_unsupported(exc):
                    raise
                global _compression_fallback_logged
                if not _compression_fallback_logged:
                    _compression_fallback_logged = True
                    main_log.info("SQL Server: o servidor não aceita BACKUP WITH COMPRESSION "
                                  f"(edição sem suporte); gravando sem compressão. Detalhe: {exc}")
                try:
                    if Path(written).is_file():  # a tentativa pode ter deixado o arquivo vazio
                        Path(written).unlink()
                except OSError as unlink_error:
                    # INIT, FORMAT da repetição sobrescreve o arquivo de qualquer forma
                    error_log.error(f"Não foi possível apagar o arquivo da tentativa com compressão "
                                    f"'{written}': {unlink_error}")
                run_backup(False)
        else:
            run_backup(False)
        execute_all(cursor, f"RESTORE VERIFYONLY FROM DISK = {disk} WITH CHECKSUM, STATS = 5",
                    sub_range(on_fraction, 0.9, 0.1))
        if use_part:
            os.replace(written, destination)
    except Exception:
        try:
            if Path(written).is_file():
                Path(written).unlink()
        except OSError as unlink_error:
            error_log.error(f"Não foi possível apagar o backup incompleto '{written}': {unlink_error}")
        raise


def list_sqlserver_databases(cursor) -> List[str]:
    """Bancos de usuário que podem ir para o backup, em ordem alfabética.

    Ficam de fora os bancos de sistema, os snapshots, o banco de distribuição da
    replicação e os que não estão ONLINE (offline, restaurando, suspeitos) ou a
    que o login não tem acesso. Funciona de SQL Server 2008 a 2019+.
    """
    excluded = ", ".join(quote_literal(name) for name in sorted(SQLSERVER_SYSTEM_DATABASES))
    cursor.execute(
        "SELECT name, state_desc, HAS_DBACCESS(name) FROM sys.databases "
        f"WHERE name NOT IN ({excluded}) AND source_database_id IS NULL AND is_distributor = 0 "
        "ORDER BY name"
    )
    databases = []
    for name, state, access in cursor.fetchall():
        if state != "ONLINE":
            main_log.info(f"SQL Server: banco '{name}' ignorado no backup (estado {state}).")
        elif not access:
            main_log.info(f"SQL Server: banco '{name}' ignorado no backup (o usuário não tem acesso).")
        else:
            databases.append(name)
    return databases


def _backup_one_sqlserver(cursor, settings: AppSettings, database: str, stamp: str,
                          ver_info: str, on_fraction: Optional[FractionCallback] = None) -> BackupResult:
    destination = sqlserver_backup_path(settings, backup_file_name(database, stamp, ".bak"))
    try:
        backup_and_verify(cursor, database, destination, on_fraction, settings.compress_backups)
    except Exception as exc:
        # backup_and_verify já removeu o arquivo incompleto; um backup anterior do mesmo nome fica intacto
        return BackupResult("SQL Server", database, False,
                            f"Falha no backup da base de dados {database} do SQL. Erro: {exc}")
    # A retenção só roda se esta máquina enxerga o arquivo recém-gravado: é a
    # garantia de que a pasta local é a mesma em que o SQL Server gravou.
    if Path(destination).is_file():
        apply_retention(Path(destination).parent, database, ".bak", settings.retention_days)
    elif settings.retention_days > 0:
        main_log.info(f"Retenção do SQL Server ignorada: '{destination}' não é acessível desta máquina.")
    return BackupResult("SQL Server", database, True,
                        f"SQL{ver_info}: backup de {database} realizado e verificado em '{destination}'!",
                        destination, verified=True)


def backup_sqlserver(settings: AppSettings, creds: SQLServerCredentials, stamp: str,
                     on_progress: Optional[ProgressCallback] = None) -> List[BackupResult]:
    """Faz o backup de todos os bancos de usuário da instância, como no MySQL."""
    if not creds.configured:
        return [BackupResult("SQL Server", "-", False, "SQL Server: servidor não configurado.")]

    try:
        connection = connect_sqlserver(creds, database="master", autocommit=True)
    except Exception as exc:
        return [BackupResult("SQL Server", "-", False, f"Erro ao conectar ao SQL Server: {exc}")]
    results = []
    try:
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT CAST(SERVERPROPERTY('ProductVersion') AS VARCHAR(50))")
            ver_row = cursor.fetchone()
            sql_version = str(ver_row[0]) if ver_row and ver_row[0] else ""
        except Exception:
            sql_version = ""
        main_log.info(f"Conexão com SQL Server bem sucedida! Versão do servidor: {sql_version or 'desconhecida'}")
        ver_info = f" (versão {sql_version})" if sql_version else ""
        try:
            targets = list_sqlserver_databases(cursor)
        except Exception as exc:
            return [BackupResult("SQL Server", "-", False, f"Erro ao listar os bancos do SQL Server: {exc}")]
        try:
            local_folder = Path(sqlserver_backup_path(settings, "x.bak")).parent
            if local_folder.is_dir():
                cleanup_stale_parts(local_folder)
        except Exception as exc:
            main_log.info(f"SQL Server: limpeza de temporários ignorada: {exc}")
        for index, database in enumerate(targets):
            label = f"SQL Server: {database}"
            on_fraction = None
            if on_progress is not None:
                on_progress(label, index, len(targets), 0.0)
                on_fraction = throttled(lambda fraction, label=label, index=index:
                                        on_progress(label, index, len(targets), fraction))
            results.append(_backup_one_sqlserver(cursor, settings, database, stamp, ver_info, on_fraction))
        cursor.close()
    finally:
        connection.close()
    if not results:
        results.append(BackupResult("SQL Server", "-", False,
                                    "SQL Server: nenhum banco de dados de usuário encontrado."))
    return results


# ---------------------------------------------------------------------------
# Ponto de entrada
# ---------------------------------------------------------------------------
def run_backup(origin: str = "manual", on_progress: Optional[ProgressCallback] = None) -> BackupReport:
    """Executa o backup de acordo com o settings.ini salvo.

    Lança BackupAlreadyRunning se outro backup (deste ou de outro processo)
    estiver em andamento. Nunca lança exceções por falhas de banco: elas são
    registradas no relatório e nos logs.
    """
    lock = InterProcessLock(BACKUP_LOCK_FILE)
    if not lock.acquire():
        raise BackupAlreadyRunning("Já existe um backup em andamento.")

    report = BackupReport(origin=origin)
    main_log.info(f"Backup iniciado ({origin}).")
    try:
        try:
            settings = load_settings()
            if not (settings.use_mysql or settings.use_sql_server):
                report.error = "Nenhum banco selecionado para backup (aba Agendamento)."
            else:
                box = SecretBox(load_key(create=False))
                creds = load_credentials(box)
                stamp = report.started.strftime(STAMP_FORMAT)
                # Cada servidor só sabe quantos bancos tem ao conectar: enquanto o MySQL
                # roda, o SQL Server conta como uma etapa.
                sql_steps = 1 if settings.use_sql_server else 0

                def mysql_progress(label: str, done: int, total: int, fraction: float) -> None:
                    if on_progress is not None:
                        on_progress(label, done, total + sql_steps, fraction)

                # Uma falha inesperada em um servidor não pode impedir o backup do outro
                if settings.use_mysql:
                    try:
                        report.results += backup_mysql(settings, creds.mysql, stamp, mysql_progress)
                    except Exception as exc:
                        exception_log.exception("Erro inesperado no backup do MySQL")
                        report.results.append(BackupResult("MySQL", "-", False, f"MySQL: erro inesperado: {exc}"))
                if settings.use_sql_server:
                    before = len(report.results)

                    def sql_progress(label: str, done: int, total: int, fraction: float) -> None:
                        if on_progress is not None:
                            on_progress(label, before + done, before + total, fraction)

                    try:
                        if on_progress is not None:
                            on_progress("SQL Server: conectando", before, before + 1, UNKNOWN)
                        report.results += backup_sqlserver(settings, creds.sqlserver, stamp, sql_progress)
                    except Exception as exc:
                        exception_log.exception("Erro inesperado no backup do SQL Server")
                        report.results.append(
                            BackupResult("SQL Server", "-", False, f"SQL Server: erro inesperado: {exc}"))
        except Exception as exc:
            report.error = f"Erro inesperado no backup: {exc}"
            exception_log.exception(report.error)  # traceback completo; a mensagem vai ao error.log abaixo

        for result in report.results:
            (main_log.info if result.success else error_log.error)(result.message)
        if report.error:
            error_log.error(report.error)
        report.finished = datetime.now()
        main_log.info(f"Backup finalizado ({origin}): {report.summary()}")
        history.record(report)  # ainda com o lock: dois processos não gravam o histórico ao mesmo tempo
    finally:
        lock.release()
    return report
