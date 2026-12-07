"""Тесты файловых хранилищ."""

import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.test import SimpleTestCase, override_settings
from whitenoise.storage import CompressedStaticFilesStorage

from personal_website.storages import (
    CustomFileSystemStorage,
    CustomS3StaticStorage,
    CustomS3Storage,
    FakerFileStorageAdapter,
    StorageType,
    select_static_storage,
    select_storage,
)
from personal_website.utils import is_s3_available

S3_AVAILABLE = is_s3_available()


class TestFileSystemStorage(SimpleTestCase):
    """Проверка доступа к хранилищу на основе локальной файловой системы."""

    @classmethod
    def setUpClass(cls) -> None:  # noqa: D102
        super().setUpClass()

    def test_storage_dir_location(self) -> None:
        """Проверить, что директория хранилища существует."""
        storage_dir = settings.MEDIA_ROOT
        path_exists = Path(storage_dir).exists()
        self.assertTrue(path_exists)


class TestCustomFileSystemStorage(SimpleTestCase):
    """Тесты для расширенного файлового хранилища."""

    def setUp(self) -> None:  # noqa: D102
        self.storage = CustomFileSystemStorage(location=settings.TEMP_ROOT, base_url="/media/")

    def test_joinpath(self) -> None:
        """Тест объединения путей."""
        result = self.storage.joinpath("path", "to", "file.txt")
        self.assertEqual(result, "path/to/file.txt")

    def test_name(self) -> None:
        """Тест получения имени файла."""
        result = self.storage.name("path/to/file.txt")
        self.assertEqual(result, "file.txt")

    def test_stem(self) -> None:
        """Тест получения имени файла без расширения."""
        result = self.storage.stem("path/to/file.txt")
        self.assertEqual(result, "file")

    def test_suffix(self) -> None:
        """Тест получения расширения файла."""
        result = self.storage.suffix("path/to/file.txt")
        self.assertEqual(result, ".txt")

    def test_with_suffix(self) -> None:
        """Тест изменения расширения файла."""
        result = self.storage.with_suffix("path/to/file.txt", ".jpg")
        self.assertEqual(result, "path/to/file.jpg")

    def test_parent(self) -> None:
        """Тест получения родительского каталога."""
        result = self.storage.parent("path/to/file.txt")
        self.assertEqual(result, "path/to")

    def test_is_absolute(self) -> None:
        """Тест проверки абсолютности пути."""
        result = self.storage.is_absolute("/path/to/file.txt")
        self.assertTrue(result)

        result = self.storage.is_absolute("path/to/file.txt")
        self.assertFalse(result)

    def test_save_and_read_bytes(self) -> None:
        """Тест сохранения и чтения файла."""
        test_content = b"Test content"
        filename = "test_file.txt"

        # Сохранить файл
        saved_name = self.storage.save(filename, ContentFile(test_content))
        self.assertTrue(self.storage.exists(saved_name))

        # Прочитать файл
        content = self.storage.read_bytes(saved_name)
        self.assertEqual(content, test_content)

        # Удалить файл
        self.storage.delete(saved_name)
        self.assertFalse(self.storage.exists(saved_name))

    def test_atomic_save_leaves_no_temp_files(self) -> None:
        """Атомарная запись не оставляет временных файлов."""
        saved_name = self.storage.save("atomic/target.txt", ContentFile(b"content"))

        files, _ = self.storage.listdir("atomic")
        self.assertEqual(files, ["target.txt"])
        self.storage.delete(saved_name)

    def test_concurrent_saves_same_name_keep_content_intact(self) -> None:
        """Параллельная запись в одно имя не смешивает содержимое.

        Каждый воркер пишет блок с уникальным байтом. Замещение выполняется
        одной операцией replace над уникальным временным файлом воркера,
        поэтому итоговое содержимое обязано совпадать с одним из блоков.
        Исключения воркеров собираются через future.result(): потерянный
        сбой записи не должен оставаться незамеченным.
        """
        filename = "atomic/concurrent.bin"
        worker_count = 8
        iterations = 25
        block_size = 65536
        markers = [bytes([0x10 + i]) * block_size for i in range(worker_count)]

        def writer(marker: bytes) -> None:
            for _ in range(iterations):
                self.storage.save(filename, ContentFile(marker))

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [executor.submit(writer, marker) for marker in markers]
            for future in futures:
                future.result()

        data = self.storage.read_bytes(filename)
        self.assertEqual(len(data), block_size)
        self.assertIn(data, markers)

        files, _ = self.storage.listdir("atomic")
        self.assertEqual(files, ["concurrent.bin"])
        self.storage.delete(filename)


@unittest.skipUnless(S3_AVAILABLE, "S3 storage is not available")
class TestCustomS3Storage(SimpleTestCase):
    """Тесты для S3 хранилища."""

    def setUp(self) -> None:  # noqa: D102
        self.storage = CustomS3Storage(
            bucket_name=settings.STORAGES["s3"]["OPTIONS"]["bucket_name"],
            access_key=settings.STORAGES["s3"]["OPTIONS"]["access_key"],
            secret_key=settings.STORAGES["s3"]["OPTIONS"]["secret_key"],
            region_name=settings.STORAGES["s3"]["OPTIONS"]["region_name"],
            endpoint_url=settings.STORAGES["s3"]["OPTIONS"]["endpoint_url"],
        )

    def test_joinpath(self) -> None:
        """Тест объединения путей для S3."""
        result = self.storage.joinpath("path", "to", "file.txt")
        self.assertEqual(result, "path/to/file.txt")

    def test_name(self) -> None:
        """Тест получения имени файла для S3."""
        result = self.storage.name("path/to/file.txt")
        self.assertEqual(result, "file.txt")

    def test_stem(self) -> None:
        """Тест получения имени файла без расширения для S3."""
        result = self.storage.stem("path/to/file.txt")
        self.assertEqual(result, "file")

    def test_suffix(self) -> None:
        """Тест получения расширения файла для S3."""
        result = self.storage.suffix("path/to/file.txt")
        self.assertEqual(result, ".txt")

    def test_with_suffix(self) -> None:
        """Тест изменения расширения файла для S3."""
        result = self.storage.with_suffix("path/to/file.txt", ".jpg")
        self.assertEqual(result, "path/to/file.jpg")

    def test_parent(self) -> None:
        """Тест получения родительского каталога для S3."""
        result = self.storage.parent("path/to/file.txt")
        self.assertEqual(result, "path/to")

    def test_is_absolute(self) -> None:
        """Тест проверки абсолютности пути для S3."""
        # S3 пути считаются абсолютными
        result = self.storage.is_absolute("s3://bucket/path/to/file.txt")
        self.assertTrue(result)

        # Обычные абсолютные пути тоже
        result = self.storage.is_absolute("/path/to/file.txt")
        self.assertTrue(result)

        # Относительные пути - нет
        result = self.storage.is_absolute("path/to/file.txt")
        self.assertFalse(result)

    def test_save_and_read_bytes(self) -> None:
        """Тест сохранения и чтения файла в S3."""
        test_content = b"Test content for S3"
        filename = "test_s3_file.txt"

        # Сохранить файл
        saved_name = self.storage.save(filename, ContentFile(test_content))
        self.assertTrue(self.storage.exists(saved_name))

        # Прочитать файл
        content = self.storage.read_bytes(saved_name)
        self.assertEqual(content, test_content)

        # Удалить файл
        self.storage.delete(saved_name)
        self.assertFalse(self.storage.exists(saved_name))

    def test_path_returns_s3_uri(self) -> None:
        """Тест возврата S3 URI для файла."""
        filename = "test_file.txt"
        path = self.storage.path(filename)
        self.assertTrue(path.startswith("s3://"))
        self.assertIn(self.storage.bucket_name, path)

    def test_save_document(self) -> None:
        """Тест сохранения документа через функцию."""
        filename = "test_document.txt"

        def write_func(stream: BytesIO) -> None:
            stream.write(b"Document content")

        saved_name = self.storage.save_document(filename, write_func)
        self.assertTrue(self.storage.exists(saved_name))

        # Прочитать и проверить содержимое
        content = self.storage.read_bytes(saved_name)
        self.assertEqual(content, b"Document content")

        # Удалить файл
        self.storage.delete(saved_name)

    def test_save(self) -> None:
        """Тест сохранения файла в S3."""
        test_content = b"Test content for S3 save method"
        filename = "test_save_file.txt"
        saved_name = self.storage.save(filename, test_content)
        self.assertTrue(self.storage.exists(saved_name))
        content = self.storage.read_bytes(saved_name)
        self.assertEqual(content, test_content)
        self.storage.delete(saved_name)
        self.assertFalse(self.storage.exists(saved_name))

    def test_save_overwrites_existing_file(self) -> None:
        """Тест перезаписи существующего файла в S3."""
        filename = "test_overwrite_file.txt"
        original_content = b"Original content"
        updated_content = b"Updated content"

        # Сохранить исходный файл
        saved_name = self.storage.save(filename, ContentFile(original_content))
        self.assertTrue(self.storage.exists(saved_name))

        # Прочитать и проверить исходное содержимое
        content = self.storage.read_bytes(saved_name)
        self.assertEqual(content, original_content)

        # Перезаписать файл новым содержимым
        self.storage.save(filename, ContentFile(updated_content))

        # Прочитать и проверить обновленное содержимое
        content = self.storage.read_bytes(saved_name)
        self.assertEqual(content, updated_content)

        # Удалить файл
        self.storage.delete(saved_name)
        self.assertFalse(self.storage.exists(saved_name))

    def test_mkdir_is_noop(self) -> None:
        """Тест что mkdir для S3 является no-op операцией."""
        # Не должно вызывать ошибок
        self.storage.mkdir("test/directory")

    def test_is_dir_always_false(self) -> None:
        """Тест что is_dir для S3 всегда возвращает False."""
        result = self.storage.is_dir("any/path")
        self.assertFalse(result)

    def test_rmdir_is_noop(self) -> None:
        """Тест что rmdir для S3 является no-op операцией."""
        # Не должно вызывать ошибок
        self.storage.rmdir("test/directory")

    def test_save_exists_read_delete_under_location(self) -> None:
        """Круг save - exists - read_bytes - delete работает под префиксом location.

        Прямые вызовы boto3 в методах хранилища обязаны адресовать ключи
        с префиксом location: без нормализации exists/delete/read_bytes
        проверяли бы корень бакета вместо префикса - ImageKit считал кэш
        отсутствующим и перегенерировал его на каждый запрос.
        """
        location_storage = self._make_storage_with_location()
        content = b"Location roundtrip"
        name = "roundtrip/loc-file.txt"

        saved_name = location_storage.save(name, ContentFile(content))
        self.assertTrue(location_storage.exists(saved_name))
        self.assertEqual(location_storage.read_bytes(saved_name), content)

        location_storage.delete(saved_name)
        self.assertFalse(location_storage.exists(saved_name))

    def test_exists_false_for_missing_file_under_location(self) -> None:
        """Отсутствующий файл не считается существующим под префиксом location."""
        location_storage = self._make_storage_with_location()
        self.assertFalse(location_storage.exists("roundtrip/no-such-file.txt"))

    def test_listdir_under_location(self) -> None:
        """Метод listdir видит файлы под префиксом location."""
        location_storage = self._make_storage_with_location()
        files = ["roundtrip/list/a.txt", "roundtrip/list/b.txt"]
        for name in files:
            location_storage.save(name, ContentFile(b"x"))
        try:
            got_files, _got_dirs = location_storage.listdir("roundtrip/list")
        finally:
            location_storage.rmtree("roundtrip/list")
        self.assertEqual(sorted(got_files), ["a.txt", "b.txt"])

    def test_get_modified_time_under_location(self) -> None:
        """get_modified_time находит объект под префиксом location."""
        location_storage = self._make_storage_with_location()
        saved_name = location_storage.save("roundtrip/mtime.txt", ContentFile(b"x"))
        try:
            modified = location_storage.get_modified_time(saved_name)
        finally:
            location_storage.delete(saved_name)
        self.assertIsNotNone(modified)

    def test_copy_file_and_replace_under_location(self) -> None:
        """copy_file и replace адресуют ключи под префиксом location."""
        location_storage = self._make_storage_with_location()
        source = location_storage.save("roundtrip/copy-src.txt", ContentFile(b"copy me"))
        target = "roundtrip/copy-dst.txt"

        location_storage.copy_file(source, target)
        self.assertTrue(location_storage.exists(target))

        moved = "roundtrip/copy-moved.txt"
        location_storage.replace(target, moved)
        self.assertFalse(location_storage.exists(target))
        self.assertTrue(location_storage.exists(moved))

        location_storage.delete(moved)
        location_storage.delete(source)

    def test_replace_keeps_object_public(self) -> None:
        """Объект после replace читается анонимно по base_url.

        CopyObject без ACL делает копию приватной. Метод replace обязан переносить
        публичность: на object-ACL-провайдерах - параметром ACL, на
        policy-серверах - политикой бакета на префикс медиа.
        """
        storage = CustomS3Storage(
            bucket_name=settings.STORAGES["s3"]["OPTIONS"]["bucket_name"],
            access_key=settings.STORAGES["s3"]["OPTIONS"]["access_key"],
            secret_key=settings.STORAGES["s3"]["OPTIONS"]["secret_key"],
            region_name=settings.STORAGES["s3"]["OPTIONS"]["region_name"],
            endpoint_url=settings.STORAGES["s3"]["OPTIONS"]["endpoint_url"],
            location=settings.S3_MEDIA_LOCATION,
        )
        content = b"public after replace"
        source = storage.save(f"publicity/{uuid.uuid4().hex[:8]}.txt", ContentFile(content))
        moved = f"publicity/{uuid.uuid4().hex[:8]}-moved.txt"
        try:
            storage.replace(source, moved)
            url = f"{storage.base_url}{settings.S3_MEDIA_LOCATION}/{moved}"
            response = requests.get(url, timeout=10)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, content)
        finally:
            storage.delete(moved)
            storage.delete(source)

    def test_rmtree_under_location(self) -> None:
        """Метод rmtree удаляет объекты под префиксом location."""
        location_storage = self._make_storage_with_location()
        names = ["roundtrip/tree/one.txt", "roundtrip/tree/two.txt"]
        for name in names:
            location_storage.save(name, ContentFile(b"x"))

        location_storage.rmtree("roundtrip/tree")
        self.assertFalse(location_storage.exists(names[0]))
        self.assertFalse(location_storage.exists(names[1]))

    def _make_storage_with_location(self) -> CustomS3Storage:
        """Создать хранилище с location-префиксом, как в продуктиве."""
        return CustomS3Storage(
            bucket_name=settings.STORAGES["s3"]["OPTIONS"]["bucket_name"],
            access_key=settings.STORAGES["s3"]["OPTIONS"]["access_key"],
            secret_key=settings.STORAGES["s3"]["OPTIONS"]["secret_key"],
            region_name=settings.STORAGES["s3"]["OPTIONS"]["region_name"],
            endpoint_url=settings.STORAGES["s3"]["OPTIONS"]["endpoint_url"],
            location="media-tests",
        )


class TestCustomS3StorageCustomDomain(SimpleTestCase):
    """Проверка построения публичных адресов через custom_domain.

    Переменная нужна, когда хранилище недоступно из интернета по своему адресу
    (локальный RustFS): адреса строятся через домен сайта, а файлы раздает nginx.
    """

    def _make_storage(self) -> CustomS3Storage:
        """Создать медиа-хранилище с бакетом и внутренним эндпоинтом."""
        return CustomS3Storage(
            bucket_name="media-bucket",
            access_key="key",
            secret_key="secret",
            region_name="us-east-1",
            endpoint_url="http://rustfs:9000",
            location=settings.S3_MEDIA_LOCATION,
            querystring_auth=False,
        )

    def test_url_without_custom_domain_uses_endpoint(self) -> None:
        """Без custom_domain адрес строится из эндпоинта и имени бакета."""
        with override_settings(AWS_S3_CUSTOM_DOMAIN=None):
            storage = self._make_storage()
            self.assertEqual(storage.url("x.jpg"), "http://rustfs:9000/media-bucket/media/x.jpg")

    @override_settings(AWS_S3_CUSTOM_DOMAIN="example.com")
    def test_url_with_custom_domain_uses_site_domain(self) -> None:
        """С custom_domain адрес строится через домен сайта."""
        storage = self._make_storage()
        self.assertEqual(storage.url("x.jpg"), "https://example.com/media/x.jpg")


class TestFakerFileStorageAdapter(SimpleTestCase):
    """Тесты для адаптера FakerFileStorageAdapter."""

    def setUp(self) -> None:
        """Настроить тестовое хранилище."""
        self.faker_storage = FakerFileStorageAdapter()

    def test_generate_filename(self) -> None:
        """Тест генерации имени файла."""
        filename = self.faker_storage.generate_filename(extension="txt", prefix="test_")
        self.assertTrue(filename.endswith(".txt"))
        self.assertIn("test_", filename)

    def test_write_text(self) -> None:
        """Тест записи текстовых данных в файл."""
        filename = "test_write_text.txt"
        data = "Тестовые текстовые данные"
        bytes_written = self.faker_storage.write_text(filename, data)
        self.assertEqual(bytes_written, len(data.encode("utf-8")))
        self.assertTrue(self.faker_storage.exists(filename))
        self.faker_storage.unlink(filename)
        self.assertFalse(self.faker_storage.exists(filename))

    def test_write_bytes(self) -> None:
        """Тест записи байтовых данных в файл."""
        filename = "test_write_bytes.txt"
        data = b"Test binary data"
        bytes_written = self.faker_storage.write_bytes(filename, data)
        self.assertEqual(bytes_written, len(data))
        self.assertTrue(self.faker_storage.exists(filename))
        self.faker_storage.unlink(filename)
        self.assertFalse(self.faker_storage.exists(filename))

    def test_exists(self) -> None:
        """Тест проверки существования файла."""
        filename = "test_exists.txt"
        data = b"Test data"
        self.assertFalse(self.faker_storage.exists(filename))
        self.faker_storage.write_bytes(filename, data)
        self.assertTrue(self.faker_storage.exists(filename))
        self.faker_storage.unlink(filename)
        self.assertFalse(self.faker_storage.exists(filename))

    def test_abspath(self) -> None:
        """Тест получения абсолютного пути к файлу."""
        filename = "test_abspath.txt"
        abs_path = self.faker_storage.abspath(filename)
        self.assertTrue(abs_path.endswith(filename))

    def test_relpath(self) -> None:
        """Тест получения относительного пути к файлу."""
        filename = "test_relpath.txt"
        rel_path = self.faker_storage.relpath(filename)
        self.assertEqual(rel_path, filename)

    def test_read(self) -> None:
        """Тест чтения данных из файла."""
        filename = "test_read.txt"
        data = b"Test read data"
        self.faker_storage.write_bytes(filename, data)
        read_data = self.faker_storage.read(filename)
        self.assertEqual(read_data, data)
        self.faker_storage.unlink(filename)

    def test_delete(self) -> None:
        """Тест удаления файла."""
        filename = "test_delete.txt"
        data = b"Test delete data"
        self.faker_storage.write_bytes(filename, data)
        self.assertTrue(self.faker_storage.exists(filename))
        self.faker_storage.delete(filename)
        self.assertFalse(self.faker_storage.exists(filename))

    def test_unlink(self) -> None:
        """Тест удаления файла через unlink."""
        filename = "test_unlink.txt"
        data = b"Test unlink data"
        self.faker_storage.write_bytes(filename, data)
        self.assertTrue(self.faker_storage.exists(filename))
        self.faker_storage.unlink(filename)
        self.assertFalse(self.faker_storage.exists(filename))

    def test_mkdir(self) -> None:
        """Тест создания директории."""
        directory = "test_directory"

        # Так как создания директории от конкретной реализации,
        # просто проверяем, что метод не вызвал ошибок
        self.faker_storage.mkdir(directory)


class TestSelectStorage(SimpleTestCase):
    """Тесты механизма выбора хранилища."""

    def test_select_storage_returns_test_storage_in_test_mode_without_s3(self) -> None:
        """В тестовом режиме без S3 select_storage возвращает тестовое хранилище."""
        with override_settings(TEST=True, STORAGE_TYPE="filesystem"):
            storage: StorageType = select_storage()
            self.assertIsInstance(storage, FileSystemStorage)
            self.assertEqual(Path(storage.location).name, "temp")

    @override_settings(TEST=True, STORAGE_TYPE="s3")
    def test_select_storage_returns_s3_storage_in_test_mode_with_s3_type(self) -> None:
        """В тестовом режиме с STORAGE_TYPE = 's3' select_storage возвращает S3 хранилище."""
        storage: StorageType = select_storage()
        self.assertIsInstance(storage, CustomS3Storage)

    @override_settings(TEST=False, STORAGE_TYPE="s3")
    def test_select_storage_returns_s3_storage_when_storage_type_is_s3(self) -> None:
        """Когда STORAGE_TYPE = 's3', select_storage возвращает S3 хранилище."""
        storage: StorageType = select_storage()
        self.assertIsInstance(storage, CustomS3Storage)

    @override_settings(TEST=False, STORAGE_TYPE="filesystem")
    def test_select_storage_returns_filesystem_storage_by_default(self) -> None:
        """По умолчанию select_storage возвращает файловое хранилище."""
        storage: StorageType = select_storage()
        self.assertIsInstance(storage, FileSystemStorage)
        self.assertNotEqual(Path(storage.location).name, "temp")


class TestSelectStaticStorage(SimpleTestCase):
    """Тесты механизма выбора хранилища статических файлов."""

    @override_settings(TEST=True, STORAGE_TYPE="s3")
    def test_select_static_storage_returns_s3_storage_in_s3_mode(self) -> None:
        """В S3-режиме select_static_storage возвращает S3 хранилище статики."""
        storage = select_static_storage()
        self.assertIsInstance(storage, CustomS3StaticStorage)

    @override_settings(TEST=True, STORAGE_TYPE="filesystem")
    def test_select_static_storage_returns_whitenoise_by_default(self) -> None:
        """Вне S3-режима select_static_storage возвращает хранилище WhiteNoise."""
        storage = select_static_storage()
        self.assertIsInstance(storage, CompressedStaticFilesStorage)


class TestCustomS3StaticStorage(SimpleTestCase):
    """Тесты S3 хранилища статических файлов."""

    def setUp(self) -> None:
        """Создать экземпляр хранилища для тестов."""
        self.storage = CustomS3StaticStorage(
            bucket_name="test-bucket",
            access_key="test-access",
            secret_key="test-secret",
            endpoint_url="https://storage.example.net",
            location="static",
        )

    def test_get_object_parameters_for_hashed_bundle(self) -> None:
        """Сборкам с хешем содержимого в имени назначается бессрочное кэширование."""
        hashed_names = [
            "main-1b645389243f4a1c.js",
            "theme-1b645389243f4a1c.min.js",
            "253-0bd3302d9ac25c92e4ee.js.LICENSE.txt",
            "static/css/main.0bd3302d9ac25c92e4ee.css",
        ]
        for name in hashed_names:
            with self.subTest(name=name):
                params = self.storage.get_object_parameters(name)
                self.assertEqual(params["CacheControl"], "public, max-age=31536000, immutable")

    def test_get_object_parameters_for_unhashed_file(self) -> None:
        """Файлам без хеша в имени назначается умеренный срок кэширования."""
        for name in ("favicon.ico", "css/base.css", "tinymce/themes/silver/theme.min.js", "main.min.js"):
            with self.subTest(name=name):
                params = self.storage.get_object_parameters(name)
                self.assertEqual(params["CacheControl"], "public, max-age=3600")
