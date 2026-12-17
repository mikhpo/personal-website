"""Команда управления Django для генерации кэша изображений галереи.

Кэш миниатюр и превью ImageKit не входит в резервную копию медиа,
поэтому после восстановления хранилища из цели он отсутствует.
Команда создает отсутствующие и устаревшие кэш-файлы для всех
фотографий, актуальный кэш пропускается.
"""

from typing import Any

from django.core.management.base import BaseCommand

from gallery.models import Photo
from gallery.services import ensure_photo_images

# Интервал вывода прогресса обработки в стандартный вывод.
PROGRESS_STEP = 100


class Command(BaseCommand):
    """Генерация кэша миниатюр и превью ImageKit для всех фотографий галереи."""

    help = "Генерация кэша миниатюр и превью ImageKit для всех фотографий галереи"

    def handle(self, *args: Any, **options: Any) -> str:  # noqa: ANN401, ARG002
        """Сгенерировать отсутствующий и устаревший кэш для всех фотографий.

        Фотографии перебираются по одной, для каждой создаются
        отсутствующие миниатюра и превью. Актуальный кэш пропускается,
        поэтому повторный запуск команды безопасен.

        Returns:
            str: Сводка обработки для стандартного вывода.
        """
        total = Photo.objects.count()
        generated = 0
        processed = 0
        for photo in Photo.objects.iterator():
            generated += ensure_photo_images(photo)
            processed += 1
            if processed % PROGRESS_STEP == 0:
                self.stdout.write(f"Обработано {processed} из {total} фотографий")
        summary = f"Обработано фотографий: {processed}, сгенерировано файлов кэша: {generated}"
        self.stdout.write(self.style.SUCCESS(summary))
        return summary
