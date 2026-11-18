"""Restauração de backups.

Assim como backup.py, este módulo não usa Qt. Regras de segurança:

* O padrão é restaurar em um banco novo: o banco de origem continua intacto.
* Substituir um banco existente exige um pedido explícito e só acontece depois
  de uma cópia de segurança verificada do banco atual.
* O arquivo é conferido antes de qualquer alteração no servidor.
* Um .sql que escolhe o próprio banco (USE, CREATE DATABASE) é recusado, porque
  gravaria em outro lugar que não o destino informado.
"""

import gzip
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zlib
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Callable, List, Optional, Tuple

from .backup import (
    BackupAlreadyRunning, DUMP_END_MARKER, FractionCallback, is_gzip, MYSQL_FOLDER, SAFETY_SUFFIX, STAMP_FORMAT_SECONDS, _NO_WINDOW, _dump_mysql,
    _write_mysql_defaults_file, backup_and_verify, backup_file_name, backup_locations, connect_mysql,
    connect_sqlserver, dump_is_complete, dump_reader, execute_all, find_mysqldump, get_mysql_databases_and_version,
    list_backups, mysql_database_sizes, quote_identifier, quote_literal, sqlserver_backup_path, sub_range,
    throttled,
)
from .locks import InterProcessLock
from .log_config import error_log, exception_log, main_log
from .paths import BACKUP_LOCK_FILE
from .security import SecretBox, load_key
from .settings import AppSettings, MySQLCredentials, SQLServerCredentials, load_credentials, load_settings

ENGINE_MYSQL = "MySQL"
ENGINE_SQLSERVER = "SQL Server"

MYSQL_RESTORE_TIMEOUT = 4 * 60 * 60
_IMPORT_CHUNK = 1024 * 1024
_CHECK_LINE_CHUNK = 1024 * 1024
# Teto de uma linha sem \n na conferência do dump (INSERTs em linha única podem ser grandes)
MAX_DUMP_LINE = 64 * 1024 * 1024

# Progresso da restauração: (etapa atual, fração da operação inteira de 0 a 1)
RestoreProgress = Callable[[str, float], None]
SYSTEM_DATABASES = {
    "information_schema", "performance_schema", "mysql", "sys", "master", "model", "msdb", "tempdb",
}
_VALID_NAME = re.compile(r"^[\w$-]{1,64}$")
_OWN_DATABASE = re.compile(rb"^\s*(USE\s|(CREATE|DROP)\s+(DATABASE|SCHEMA)\s)", re.IGNORECASE)


_INSERT_START = re.compile(rb"^\s*(INSERT|REPLACE)\s", re.IGNORECASE)


class RestoreError(RuntimeError):
    """Falha com uma mensagem pronta para mostrar ao usuário."""


@dataclass
class BackupFile:
    engine: str
    database: str
    moment: datetime
    path: Path
    size: Optional[int] = None


@dataclass
class RestoreRequest:
    engine: str
    path: str
    target: str
    replace: bool = False


def available_backups(settings: AppSettings) -> List[BackupFile]:
    """Backups visíveis desta máquina, do mais recente ao mais antigo."""
    found = []
    for engine, folder, extension in backup_locations(settings):
        for database, backups in list_backups(folder, extension).items():
            for moment, path in backups:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = None
                found.append(BackupFile(engine, database, moment, path, size))
    return sorted(found, key=lambda backup: backup.moment, reverse=True)


def original_database(database: str) -> str:
    return database[:-len(SAFETY_SUFFIX)] if database.endswith(SAFETY_SUFFIX) else database


def suggested_target(database: str) -> str:
    return f"{original_database(database)}_restaurado"[:64]


def target_problem(target: str) -> Optional[str]:
    """Motivo para recusar o nome do banco de destino, ou None."""
    if not _VALID_NAME.fullmatch(target):
        return "Use só letras, números, _, - e $ no nome do banco (até 64 caracteres)."
    if target.lower() in SYSTEM_DATABASES:
        return "Este é um banco do sistema e não pode ser usado como destino."
    return None


def check_sql_dump(path: Path) -> None:
    """Confere um .sql antes de tocar no servidor."""
    not_complete = "Este arquivo não é um dump completo do mysqldump."
    try:
        compressed = is_gzip(path)
        # .sql simples: o marcador final se confere barato pelo fim do arquivo.
        # .gz: o marcador é conferido no mesmo laço, para descomprimir uma vez só.
        if not compressed and not dump_is_complete(path):
            raise RestoreError(not_complete)
        tail = b""
        try:
            with dump_reader(path) as (file, _position):
                in_insert = False  # linhas dentro de um INSERT multilinha são dados, não comandos
                first = b""
                line_length = 0
                while True:
                    chunk = file.readline(_CHECK_LINE_CHUNK)
                    if not chunk:
                        break
                    if compressed:
                        tail = (tail + chunk)[-1024:]
                    if line_length == 0:
                        first = chunk
                    line_length += len(chunk)
                    if line_length > MAX_DUMP_LINE:
                        raise RestoreError("Este arquivo tem uma linha grande demais para um dump do mysqldump.")
                    if not (chunk.endswith(b"\n") or len(chunk) < _CHECK_LINE_CHUNK):
                        continue  # a linha continua no próximo pedaço
                    line_length = 0
                    if in_insert:
                        in_insert = not chunk.rstrip().endswith(b";")
                    elif _INSERT_START.match(first):
                        in_insert = not chunk.rstrip().endswith(b";")
                    elif _OWN_DATABASE.match(first):
                        raise RestoreError("Este arquivo escolhe o próprio banco (USE ou CREATE DATABASE), "
                                           "então não gravaria no destino informado.")
        except (EOFError, zlib.error):
            raise RestoreError(not_complete)
        except OSError as exc:
            if compressed and isinstance(exc, gzip.BadGzipFile):
                raise RestoreError(not_complete)
            raise
        if compressed and DUMP_END_MARKER not in tail:
            raise RestoreError(not_complete)
    except OSError as exc:
        raise RestoreError(f"Não foi possível ler o arquivo: {exc}")


# ---------------------------------------------------------------------------
# MySQL
# ---------------------------------------------------------------------------
def find_mysql_client(settings: AppSettings) -> Optional[str]:
    """O cliente mysql da mesma instalação do mysqldump, para as versões combinarem."""
    dump = find_mysqldump(settings.mysqldump_path.strip())
    if dump:
        sibling = Path(dump).with_name("mysql" + Path(dump).suffix)
        if sibling.is_file():
            return str(sibling)
    return shutil.which("mysql")


def _quote_mysql(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _mysql_statement(creds: MySQLCredentials, statement: str) -> None:
    connection = connect_mysql(creds)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(statement)
        finally:
            cursor.close()
    finally:
        connection.close()


def _import_dump(client: str, creds: MySQLCredentials, target: str, path: str,
                 on_fraction: Optional[FractionCallback] = None) -> None:
    total = max(os.path.getsize(path), 1)
    defaults_file = _write_mysql_defaults_file(creds)
    timed_out = threading.Event()
    try:
        with dump_reader(path) as (dump, position), tempfile.TemporaryFile() as errors:
            # IMPORTANTE: --defaults-extra-file DEVE ser o primeiro argumento
            process = subprocess.Popen(
                [client, f"--defaults-extra-file={defaults_file}", "--default-character-set=utf8",
                 f"--database={target}"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=errors,
                creationflags=_NO_WINDOW,
            )

            def expire() -> None:
                timed_out.set()
                process.kill()

            # O cronômetro também cobre uma escrita travada no pipe (cliente parado)
            watchdog = threading.Timer(MYSQL_RESTORE_TIMEOUT, expire)
            watchdog.daemon = True
            watchdog.start()
            read_error = None
            try:
                while True:
                    try:
                        chunk = dump.read(_IMPORT_CHUNK)
                    except (OSError, EOFError, zlib.error) as exc:
                        read_error = exc  # arquivo ilegível/corrompido: não é culpa do cliente
                        break
                    if not chunk:
                        break
                    try:
                        process.stdin.write(chunk)
                    except OSError:
                        break  # o cliente terminou antes (erro no SQL): o motivo está no stderr
                    if on_fraction is not None:
                        # posição no arquivo em disco: num .gz acompanha o tamanho comprimido
                        on_fraction(min(1.0, position() / total))
                if read_error is not None:
                    process.kill()  # não deixa o cliente com um SQL pela metade
                try:
                    process.stdin.close()
                except OSError:
                    pass
                returncode = process.wait()
            except BaseException:
                process.kill()
                process.wait()
                raise
            finally:
                watchdog.cancel()
            errors.seek(0)
            stderr = errors.read().decode("utf-8", errors="replace").strip()
    finally:
        try:
            os.unlink(defaults_file)
        except OSError:
            pass
    if read_error is not None:
        raise RestoreError(f"arquivo de backup corrompido ou ilegível: {read_error}")
    if timed_out.is_set():
        raise RestoreError("tempo limite excedido")
    if returncode != 0:
        raise RestoreError(stderr or f"mysql retornou o código {returncode}")


def _safety_copy_mysql(settings: AppSettings, creds: MySQLCredentials, target: str, version: str,
                       on_fraction: Optional[FractionCallback] = None) -> str:
    mysqldump = find_mysqldump(settings.mysqldump_path.strip())
    if not mysqldump:
        raise RestoreError("mysqldump.exe não encontrado: sem ele não há como copiar o banco atual.")
    folder = settings.backup_root / MYSQL_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime(STAMP_FORMAT_SECONDS)
    extension = ".sql.gz" if settings.compress_backups else ".sql"
    destination = folder / backup_file_name(target + SAFETY_SUFFIX, stamp, extension)
    if destination.exists():
        raise RestoreError(f"Já existe uma cópia de segurança '{destination.name}': aguarde um segundo e tente de novo.")
    estimate = mysql_database_sizes(creds).get(target) if on_fraction is not None else None
    result = _dump_mysql(mysqldump, creds, target, destination, version, estimate, on_fraction)
    if not result.success:
        raise RestoreError(f"Restauração cancelada: não foi possível copiar o banco atual. {result.message}")
    return str(destination)


def _stage(on_progress: Optional[RestoreProgress], label: str, start: float,
           span: float) -> Optional[FractionCallback]:
    """Anuncia a etapa e devolve o callback da fração dela, convertida para a operação inteira."""
    if on_progress is None:
        return None
    on_progress(label, start)
    return throttled(sub_range(lambda fraction: on_progress(label, fraction), start, span))


def _recover_mysql(client: str, creds: MySQLCredentials, target: str, quoted: str, safety_copy: str) -> bool:
    """Recria o banco e reimporta a cópia de segurança. Devolve True se deu certo."""
    try:
        try:
            _mysql_statement(creds, f"DROP DATABASE IF EXISTS {quoted}")  # descarta o que ficou pela metade
        except Exception as drop_error:
            error_log.error(f"Recuperação de '{target}': não foi possível limpar o banco: {drop_error}")
        _mysql_statement(creds, f"CREATE DATABASE {quoted}")
        _import_dump(client, creds, target, safety_copy)
        main_log.info(f"Banco '{target}' recuperado a partir de '{safety_copy}'.")
        return True
    except Exception as recover_error:
        error_log.error(f"Recuperação de '{target}' a partir de '{safety_copy}' falhou: {recover_error}")
        return False


def _restore_mysql(request: RestoreRequest, settings: AppSettings, creds: MySQLCredentials,
                   on_progress: Optional[RestoreProgress] = None) -> str:
    check_sql_dump(Path(request.path))
    client = find_mysql_client(settings)
    if not client:
        raise RestoreError("mysql.exe não encontrado: ele fica na mesma pasta do mysqldump.exe.")

    databases, version = get_mysql_databases_and_version(creds)
    exists = request.target.lower() in (database.lower() for database in databases)
    if exists != request.replace:
        raise RestoreError(f"O banco '{request.target}' já existe." if exists
                           else f"O banco '{request.target}' não existe.")

    quoted = _quote_mysql(request.target)
    safety_copy = None
    if request.replace:
        safety_copy = _safety_copy_mysql(settings, creds, request.target, version,
                                         _stage(on_progress, "Cópia de segurança", 0.0, 0.4))
        main_log.info(f"Cópia de segurança de '{request.target}' gravada em '{safety_copy}'.")
        _mysql_statement(creds, f"DROP DATABASE {quoted}")
    try:
        _mysql_statement(creds, f"CREATE DATABASE {quoted}")
        start = 0.4 if request.replace else 0.0
        _import_dump(client, creds, request.target, request.path,
                     _stage(on_progress, "Restaurando", start, 1.0 - start))
    except Exception as exc:
        if safety_copy:
            recovered = _recover_mysql(client, creds, request.target, quoted, safety_copy)
            outcome = ("O conteúdo anterior foi recuperado a partir da cópia de segurança." if recovered
                       else "A recuperação automática falhou: o banco pode estar removido ou incompleto.")
            raise RestoreError(f"A restauração falhou. {outcome} "
                               f"O conteúdo anterior está em '{safety_copy}'. Erro: {exc}")
        try:
            _mysql_statement(creds, f"DROP DATABASE {quoted}")  # só apaga o que foi criado acima
        except Exception as drop_error:
            error_log.error(f"Não foi possível apagar o banco incompleto '{request.target}': {drop_error}")
        raise RestoreError(f"A restauração falhou. Erro: {exc}")
    return _success_text(request, safety_copy)


# ---------------------------------------------------------------------------
# SQL Server
# ---------------------------------------------------------------------------
def _server_folders(cursor) -> Tuple[PureWindowsPath, PureWindowsPath]:
    """Pastas de dados e de log. As propriedades não existem no 2008: nele vale a pasta do master."""
    cursor.execute("SELECT CAST(SERVERPROPERTY('InstanceDefaultDataPath') AS NVARCHAR(400)), "
                   "CAST(SERVERPROPERTY('InstanceDefaultLogPath') AS NVARCHAR(400))")
    row = cursor.fetchone()
    if row and row[0] and row[1]:
        return PureWindowsPath(row[0]), PureWindowsPath(row[1])
    cursor.execute("SELECT physical_name FROM sys.master_files WHERE database_id = 1 ORDER BY file_id")
    files = cursor.fetchall()
    return PureWindowsPath(files[0][0]).parent, PureWindowsPath(files[1][0]).parent


def _file_moves(cursor, disk: str, target: str) -> List[str]:
    """Cláusulas MOVE: arquivos com o nome do destino, para não colidir com os do banco de origem."""
    data_folder, log_folder = _server_folders(cursor)
    cursor.execute(f"RESTORE FILELISTONLY FROM DISK = {disk}")
    rows = cursor.fetchall()
    while cursor.nextset():
        pass
    moves = []
    data_count = log_count = 0
    for row in rows:  # colunas: LogicalName, PhysicalName, Type...
        if str(row[2]).upper() == "L":
            name = f"{target}_log{f'_{log_count}' if log_count else ''}.ldf"
            path = log_folder / name
            log_count += 1
        else:
            name = f"{target}.mdf" if not data_count else f"{target}_{data_count}.ndf"
            path = data_folder / name
            data_count += 1
        moves.append(f"MOVE {quote_literal(row[0])} TO {quote_literal(str(path))}")
    return moves


def _restore_sqlserver(request: RestoreRequest, settings: AppSettings, creds: SQLServerCredentials,
                       on_progress: Optional[RestoreProgress] = None) -> str:
    target = quote_identifier(request.target)
    disk = quote_literal(request.path)
    # A sessão não pode estar no banco que será substituído, por isso nunca abre no banco configurado
    connection = connect_sqlserver(replace(creds, database=""), database="master", autocommit=True)
    try:
        cursor = connection.cursor()
        cursor.execute(f"SELECT COUNT(*) FROM sys.databases WHERE name = {quote_literal(request.target)}")
        exists = cursor.fetchone()[0] > 0
        if exists != request.replace:
            raise RestoreError(f"O banco '{request.target}' já existe." if exists
                               else f"O banco '{request.target}' não existe.")

        execute_all(cursor, f"RESTORE VERIFYONLY FROM DISK = {disk} WITH STATS = 5",
                    _stage(on_progress, "Conferindo o arquivo", 0.0, 0.1))
        moves = _file_moves(cursor, disk, request.target)
        safety_copy = None
        if request.replace:
            stamp = datetime.now().strftime(STAMP_FORMAT_SECONDS)
            file_name = backup_file_name(request.target + SAFETY_SUFFIX, stamp, ".bak")
            safety_copy = sqlserver_backup_path(settings, file_name)
            if Path(safety_copy).exists():
                raise RestoreError(f"Já existe uma cópia de segurança '{file_name}': "
                                   "aguarde um segundo e tente de novo.")
            backup_and_verify(cursor, request.target, safety_copy,
                              _stage(on_progress, "Cópia de segurança", 0.1, 0.4))
            main_log.info(f"Cópia de segurança de '{request.target}' gravada em '{safety_copy}'.")

        options = ", ".join(moves + (["REPLACE"] if request.replace else []) + ["STATS = 5"])
        start = 0.5 if request.replace else 0.1
        try:
            if request.replace:
                execute_all(cursor, f"ALTER DATABASE {target} SET SINGLE_USER WITH ROLLBACK IMMEDIATE")
            execute_all(cursor, f"RESTORE DATABASE {target} FROM DISK = {disk} WITH {options}",
                        _stage(on_progress, "Restaurando", start, 1.0 - start))
        except Exception as exc:
            _undo_failed_restore(cursor, request, target)
            if safety_copy:
                raise RestoreError(f"A restauração falhou. Se o banco '{request.target}' ficou incompleto, "
                                   f"o conteúdo anterior está em '{safety_copy}'. Erro: {exc}")
            raise RestoreError(f"A restauração falhou. Erro: {exc}")
        cursor.close()
    finally:
        connection.close()
    return _success_text(request, safety_copy)


def _undo_failed_restore(cursor, request: RestoreRequest, target: str) -> None:
    """Devolve o acesso ao banco substituído ou remove o que sobrou de um banco novo."""
    statement = (f"ALTER DATABASE {target} SET MULTI_USER" if request.replace
                 else f"IF DB_ID({quote_literal(request.target)}) IS NOT NULL DROP DATABASE {target}")
    try:
        execute_all(cursor, statement)
    except Exception as exc:
        error_log.error(f"Não foi possível desfazer a restauração de '{request.target}': {exc}")


# ---------------------------------------------------------------------------
# Ponto de entrada
# ---------------------------------------------------------------------------
def _success_text(request: RestoreRequest, safety_copy: Optional[str]) -> str:
    text = f"Backup restaurado no banco '{request.target}'."
    if safety_copy:
        text += f" O conteúdo anterior está em '{safety_copy}'."
    return text


_restores_running = 0
_restores_guard = threading.Lock()


def is_restore_running() -> bool:
    """True enquanto há uma restauração em andamento neste processo."""
    return _restores_running > 0


def restore_backup(request: RestoreRequest, on_progress: Optional[RestoreProgress] = None) -> str:
    """Restaura o backup e devolve a mensagem de sucesso.

    Lança BackupAlreadyRunning durante um backup (a mesma trava impede que um
    backup copie um banco pela metade) e RestoreError nas demais falhas.
    """
    global _restores_running
    problem = target_problem(request.target)
    if problem:
        raise RestoreError(problem)
    lock = InterProcessLock(BACKUP_LOCK_FILE)
    if not lock.acquire():
        raise BackupAlreadyRunning("Há um backup em andamento. Tente de novo quando ele terminar.")
    with _restores_guard:
        _restores_running += 1
    try:
        return _run_restore(request, on_progress, lock)
    finally:
        with _restores_guard:
            _restores_running -= 1


def _run_restore(request: RestoreRequest, on_progress: Optional[RestoreProgress], lock) -> str:

    action = "substituindo" if request.replace else "em banco novo"
    main_log.info(f"Restauração iniciada ({action}): '{request.path}' em '{request.target}'.")
    try:
        settings = load_settings()
        creds = load_credentials(SecretBox(load_key(create=False)))
        if request.engine == ENGINE_MYSQL:
            message = _restore_mysql(request, settings, creds.mysql, on_progress)
        else:
            message = _restore_sqlserver(request, settings, creds.sqlserver, on_progress)
    except RestoreError as exc:
        error_log.error(f"Restauração de '{request.path}': {exc}")
        raise
    except Exception as exc:
        exception_log.exception("Erro inesperado na restauração")
        raise RestoreError(f"Erro na restauração: {exc}")
    finally:
        lock.release()
    main_log.info(message)
    return message
