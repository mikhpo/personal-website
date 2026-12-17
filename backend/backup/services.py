"""Оркестрация системы резервного копирования.

Выполнение операций над БД и медиа: создание дампов, зеркальная
синхронизация в цели, проверка целей (verify), восстановление
и локальный ретеншн. Операции копирования выполняет инструмент
rclone (модуль backup.rclone), адресация медиа-хранилища -
backup.utils, запуск внешних команд - backup.process.
"""

import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import CommandError

from backup import rclone
from backup.process import pipe_commands, run_command
from backup.utils import (
    BYTES_PER_KIB,
    DUMP_FLAGS,
    RETENTION_SLACK_DAYS,
    SECONDS_PER_DAY,
    dump_filename,
    is_s3,
    latest_dump,
    load_target_list,
    pg_env,
    require_media_env,
    require_pg_env,
)

logger = logging.getLogger(settings.PROJECT_NAME)


# --- БД: бэкап ---------------------------------------------------------------


def dump_database() -> tuple[str, str]:
    """Создать дамп БД и проверить его читаемость. Вернуть имя и путь.

    Дамп пишется утилитой pg_dump в BACKUP_ROOT/db/ и проверяется чтением
    оглавления pg_restore -l.

    Returns:
        tuple[str, str]: Имя файла дампа и путь к нему.

    Raises:
        CommandError: Не заданы параметры БД, pg_dump/pg_restore не найдены,
            дамп не создан, пуст или не читается.

    Example:
        >>> dump_name, dump_path = dump_database()
        >>> dump_name.endswith(".dump")
        True
    """
    require_pg_env()
    db_name = settings.DATABASES["default"]["NAME"]
    dump_name = dump_filename(db_name)
    dump_dir = Path(settings.BACKUP_ROOT) / "db"
    dump_dir.mkdir(parents=True, exist_ok=True)
    dump_path = dump_dir / dump_name
    logger.info("Создание дампа БД %s: %s", db_name, dump_path)
    if not shutil.which("pg_dump"):
        msg = "локальный pg_dump не найден: установите клиент PostgreSQL или запустите приложение в Docker Compose"
        raise CommandError(msg)
    run_command(["pg_dump", *DUMP_FLAGS, "-f", str(dump_path)], env=pg_env())
    if not dump_path.is_file() or dump_path.stat().st_size == 0:
        msg = f"дамп не создан или пуст: {dump_path}"
        raise CommandError(msg)
    result = run_command(
        ["pg_restore", "-l", str(dump_path)],
        env=pg_env(),
        capture=True,
        check=False,
    )
    if result.returncode != 0:
        msg = f"созданный дамп не читается pg_restore -l: {dump_path}"
        raise CommandError(msg)
    size_kb = dump_path.stat().st_size // BYTES_PER_KIB
    logger.info("Дамп создан: %s (%s KiB)", dump_path, size_kb)
    return dump_name, str(dump_path)


def apply_local_retention(backup_root: str, retention_days: int) -> None:
    """Удалить локальные дампы старше порога (аналог find -mtime +N).

    Args:
        backup_root (str): Каталог резервных копий (BACKUP_ROOT). Дампы
            ищутся в его подкаталоге db/.
        retention_days (int): Срок хранения дампов в днях.
    """
    cutoff = time.time() - (retention_days - RETENTION_SLACK_DAYS) * SECONDS_PER_DAY
    db_dir = Path(backup_root) / "db"
    if not db_dir.is_dir():
        return
    for entry in db_dir.iterdir():
        if entry.is_file() and entry.name.endswith(".dump") and entry.stat().st_mtime < cutoff:
            entry.unlink()


def apply_retention(target_addresses: list[str], retention_days: int) -> None:
    """Удалить дампы старше retention_days дней в целях и локально.

    Args:
        target_addresses (list[str]): Адреса целей БД.
        retention_days (int): Срок хранения дампов в днях.
    """
    logger.info("Ретеншн дампов: %s дней", retention_days)
    for address in target_addresses:
        rclone.prune_dumps(address, retention_days)
    apply_local_retention(settings.BACKUP_ROOT, retention_days)


def verify_db_targets(db_targets: list[str]) -> None:
    """Проверка целей БД: свежесть дампов и читаемость последнего.

    Дамп не выгружается на диск: оглавление читается конвейером
    dump_source_command | pg_restore -l.

    Args:
        db_targets (list[str]): Адреса целей БД.

    Raises:
        CommandError: Хотя бы одна цель недоступна, без дампов, с нечитаемым
            или несвежим дампом.
    """
    failures = 0
    for address in db_targets:
        try:
            target_dumps = rclone.dumps(address)
        except CommandError:
            logger.info("Цель %s (БД): недоступна", address)
            failures += 1
            continue
        if not target_dumps:
            logger.info("Цель %s (БД): дампов нет", address)
            failures += 1
            continue
        latest = latest_dump(target_dumps)
        fresh = rclone.has_fresh_dump(address)
        try:
            pipe_commands(rclone.dump_source_command(address, latest), ["pg_restore", "-l"], env=pg_env())
        except CommandError:
            logger.info("Цель %s (БД): дамп %s не читается pg_restore -l", address, latest)
            failures += 1
        else:
            logger.info(
                "Цель %s (БД): дамп %s, свежесть %s, pg_restore -l ок",
                address,
                latest,
                "да" if fresh else "нет",
            )
        if not fresh:
            failures += 1
    if failures:
        msg = f"проверка целей БД завершилась с ошибками: {failures}"
        raise CommandError(msg)
    logger.info("Проверка целей БД пройдена")


def backup_db(*, verify: bool = False) -> dict[str, Any] | None:
    """Резервное копирование БД в цели либо проверка целей (verify=True).

    Список целей берется из BACKUP_TARGETS. При пустом списке бэкап
    пропускается с записью в журнал, а проверка считается ошибкой.
    После копирования выполняется ретеншн BACKUP_DB_RETENTION_DAYS.

    Args:
        verify (bool): True - проверить существующие дампы целей вместо
            создания нового дампа.

    Returns:
        dict[str, Any] | None: Данные для отчета (цели, имя и объем дампа,
        ретеншн, число оставшихся дампов) при реальном запуске. None при
        проверке целей либо пустом списке целей.

    Raises:
        CommandError: При verify=True цели не настроены либо проверка
            выявила ошибки. При бэкапе - отказ дампа или копирования.

    Example:
        >>> backup_db()  # эквивалент: python backend/manage.py backup_db
        >>> backup_db(verify=True)  # эквивалент: backup_db --verify
    """
    db_targets = load_target_list(settings.BACKUP_TARGETS)
    if verify:
        if not db_targets:
            msg = "цели БД не настроены: BACKUP_TARGETS пуст"
            raise CommandError(msg)
        verify_db_targets(db_targets)
        return None
    if not db_targets:
        logger.info("БД не копируется: BACKUP_TARGETS пуст")
        return None
    resolved = db_targets
    dump_name, dump_path = dump_database()
    dump_size = Path(dump_path).stat().st_size
    for address in resolved:
        logger.info("Копирование дампа в цель %s", address)
        rclone.push_dump(address, dump_path, dump_name)
    apply_retention(resolved, settings.BACKUP_DB_RETENTION_DAYS)
    remaining = len(list((Path(settings.BACKUP_ROOT) / "db").glob("*.dump")))
    logger.info("Резервное копирование БД завершено")
    return {
        "targets": list(resolved),
        "dump_name": dump_name,
        "dump_size": dump_size,
        "retention_days": settings.BACKUP_DB_RETENTION_DAYS,
        "remaining": remaining,
    }


# --- БД: восстановление ------------------------------------------------------


def pg_restore_args() -> list[str]:
    """Аргументы pg_restore для полного восстановления текущей БД.

    Returns:
        list[str]: Команда с флагами формата, очистки объектов перед
        восстановлением (--clean --if-exists) и именем базы из настроек.
        Путь к файлу дампа или чтение из stdin добавляет вызывающий.

    Example:
        >>> pg_restore_args()
        ['pg_restore', '-Fc', '--no-owner', '--no-privileges', '--clean', '--if-exists', '-d', 'personal_website']
    """
    db_name = settings.DATABASES["default"]["NAME"]
    return ["pg_restore", "-Fc", "--no-owner", "--no-privileges", "--clean", "--if-exists", "-d", db_name]


def ensure_pg_restore() -> None:
    """Проверить параметры БД и наличие локального pg_restore.

    Raises:
        CommandError: Не заданы параметры БД либо pg_restore не найден.
    """
    require_pg_env()
    if not shutil.which("pg_restore"):
        msg = "локальный pg_restore не найден: установите клиент PostgreSQL или запустите приложение в Docker Compose"
        raise CommandError(msg)


def restore_database(dump_path: str) -> None:
    """Восстановить БД из дампа по пути на диске.

    Args:
        dump_path (str): Путь к файлу дампа в формате pg_dump -Fc.

    Raises:
        CommandError: Параметры БД не заданы, pg_restore не найден либо
            восстановление завершилось с ошибкой.

    Example:
        >>> restore_database("/srv/backups/db/personal_website_2026-08-25_1301.dump")
    """
    ensure_pg_restore()
    logger.info("Восстановление БД из %s", dump_path)
    run_command([*pg_restore_args(), dump_path], env=pg_env())
    logger.info("База данных восстановлена")


def restore_dump_stream(source_command: list[str]) -> None:
    """Восстановить БД из потока дампа, передаваемого источником в stdout.

    Дамп не выгружается на диск: источник (rclone cat) передается
    в pg_restore конвейером через канал в памяти.

    Args:
        source_command (list[str]): Команда источника, выводящая дамп
            в stdout (см. dump_source_command).

    Raises:
        CommandError: Параметры БД не заданы, pg_restore не найден либо
            конвейер завершился с ошибкой.

    Example:
        >>> restore_dump_stream(["rclone", "cat", "yadisk:site-backup/db/db_2026.dump"])
    """
    ensure_pg_restore()
    logger.info("Восстановление БД из потока: %s", " ".join(source_command))
    pipe_commands(source_command, pg_restore_args(), env=pg_env())
    logger.info("База данных восстановлена")


def restore_db(source_arg: str, dump_name: str | None = None) -> None:
    """Восстановить БД из локального файла дампа либо из дампа цели.

    Args:
        source_arg (str): Путь к файлу дампа на диске либо адрес цели.
            Для цели берется последний дамп, если dump_name не задан.
        dump_name (str | None): Имя конкретного дампа в db/ цели.

    Raises:
        CommandError: Цель не определена, db/ цели недоступен либо
            восстановление завершилось с ошибкой.

    Example:
        >>> restore_db("yadisk:site-backup")  # последний дамп цели
        >>> restore_db("/tmp/db_2026-08-25_1301.dump")  # локальный файл
        >>> restore_db("yadisk:site-backup", dump_name="db_2026-08-24_2301.dump")
    """
    if Path(source_arg).is_file():
        restore_database(source_arg)
    else:
        if not dump_name:
            try:
                target_dumps = rclone.dumps(source_arg)
            except CommandError:
                msg = f"db/ цели {source_arg} недоступен"
                raise CommandError(msg) from None
            dump_name = latest_dump(target_dumps)
        logger.info("Дамп БД: %s (цель %s)", dump_name, source_arg)
        restore_dump_stream(rclone.dump_source_command(source_arg, dump_name))
    logger.info("Проверка целостности (счетчики таблиц, примененные миграции) - скилл postgresql-restore")


# --- Медиа -------------------------------------------------------------------


def media_source_stats() -> tuple[int, int]:
    """Число и суммарный объем объектов медиа в хранилище без кэша ImageKit.

    Returns:
        tuple[int, int]: Количество объектов и суммарный размер в байтах.
        Источник - медиа-бакет при STORAGE_TYPE=s3 (rclone size) либо
        каталог MEDIA_ROOT (os.walk). Кэш исключается тем же фильтром,
        что и из резервной копии.
    """
    if is_s3():
        return rclone.media_size()
    count = 0
    size = 0
    for root, dirs, files in os.walk(settings.MEDIA_ROOT):
        if Path(root) == Path(settings.MEDIA_ROOT):
            dirs[:] = [name for name in dirs if name != "CACHE"]
        for name in files:
            count += 1
            size += (Path(root) / name).stat().st_size
    return count, size


def media_source_count() -> int:
    """Число объектов медиа в хранилище (см. media_source_stats)."""
    return media_source_stats()[0]


def verify_media(media_targets: list[str]) -> None:
    """Проверка медиа-целей: наличие содержимого storage/ и число объектов.

    Ошибка - пустой или недоступный storage/ цели при непустом источнике.
    Любое расхождение числа объектов с источником - предупреждение
    в журнале: зеркало полное, расхождений быть не должно.

    Args:
        media_targets (list[str]): Адреса медиа-целей.

    Raises:
        CommandError: Хотя бы одна цель без содержимого при непустом источнике.
    """
    failures = 0
    source_count = media_source_count()
    for address in media_targets:
        target_count = rclone.media_count(address)
        if source_count > 0 and target_count == 0:
            logger.info("Цель %s (медиа): пусто при %s объектах источника", address, source_count)
            failures += 1
            continue
        if target_count != source_count:
            logger.info(
                "Цель %s (медиа): предупреждение - %s объектов против %s в источнике",
                address,
                target_count,
                source_count,
            )
        else:
            logger.info("Цель %s (медиа): %s объектов (источник: %s)", address, target_count, source_count)
    if failures:
        msg = f"проверка медиа-целей завершилась с ошибками: {failures}"
        raise CommandError(msg)
    logger.info("Проверка медиа-целей пройдена")


def backup_media(*, verify: bool = False) -> dict[str, Any] | None:
    """Зеркальная синхронизация медиа в цели либо проверка целей (verify=True).

    Список целей берется из BACKUP_TARGETS. При пустом списке
    копирование пропускается с записью в журнал, а проверка считается
    ошибкой. Синхронизация зеркальная: объекты, исчезнувшие из
    хранилища, удаляются из целей.

    Args:
        verify (bool): True - проверить существующее содержимое целей
            вместо синхронизации.

    Returns:
        dict[str, Any] | None: Данные для отчета (цели, число объектов
        и суммарный объем хранилища) при реальном запуске. None при
        проверке целей либо пустом списке целей.

    Raises:
        CommandError: При STORAGE_TYPE=s3 не заданы обязательные настройки. При verify=True цели не настроены
        либо проверка выявила ошибки. При синхронизации - отказ команды.

    Example:
        >>> backup_media()  # эквивалент: python backend/manage.py backup_media
        >>> backup_media(verify=True)  # эквивалент: backup_media --verify
    """
    require_media_env()
    media_targets = load_target_list(settings.BACKUP_TARGETS)
    if verify:
        if not media_targets:
            msg = "цели медиа не настроены: BACKUP_TARGETS пуст"
            raise CommandError(msg)
        verify_media(media_targets)
        return None
    if not media_targets:
        logger.info("Медиа не копируется: BACKUP_TARGETS пуст")
        return None
    resolved = media_targets
    for address in resolved:
        logger.info("Синхронизация медиа в цель %s", address)
        rclone.sync_media(address, settings.BACKUP_MODIFY_WINDOW)
    count, size = media_source_stats()
    logger.info("Резервное копирование медиа завершено")
    return {
        "targets": list(resolved),
        "count": count,
        "size": size,
    }


def restore_media(target_name: str) -> None:
    """Восстановить медиа из storage/ цели в хранилище.

    Копирование недеструктивное: файлы хранилища, отсутствующие в цели,
    не удаляются. Пустая цель - восстановление пропускается с записью
    в журнал.

    Args:
        target_name (str): Адрес цели с резервной копией медиа.

    Raises:
        CommandError: При STORAGE_TYPE=s3 не заданы обязательные настройки,
            цель не определена либо копирование завершилось с ошибкой.

    Example:
        >>> restore_media("yadisk:site-backup")  # медиа из storage/ цели
    """
    require_media_env()
    if rclone.media_count(target_name) == 0:
        logger.info("В цели %s нет медиа - восстановление пропущено", target_name)
        return
    logger.info("Источник: цель %s (%s/storage)", target_name, target_name)
    rclone.pull_media(target_name)
    logger.info("Медиа восстановлены")
